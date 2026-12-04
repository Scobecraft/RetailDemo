// channel.go – „Schaufenster-Kanal" für Fernseher im Laden.
//
// Der Druckmonitor-PC macht im LAN/WLAN einen durchgehenden Video-Kanal auf (Werbe-Videos in
// Dauerschleife, und nur WÄHREND eines echten Drucks die Live-Kamera dazwischen) und bietet ihn per
// DLNA an – der Fernseher findet ihn unter „Quellen → Netzwerk/Medienserver".
//
// Technik: Die Werbe-Videos werden einheitlich nach MPEG-TS umgewandelt (seg/*.ts). Ein einziger
// ffmpeg-Prozess spielt die Liste (playlist.txt) in Dauerschleife (-stream_loop -1 -f concat) und gibt
// einen fortlaufenden MPEG-TS-Strom aus, den wir an alle verbundenen Fernseher verteilen. Geänderte
// Segmente/Playlist werden beim nächsten Schleifendurchlauf automatisch neu gelesen – deshalb lässt sich
// die Kamera ohne Neustart ein-/ausblenden.
package main

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"time"
)

const channelPort = 8092

// ChannelItem – ein Medienobjekt aus der Server-Playlist (wie die Handys es bekommen).
type ChannelItem struct {
	ID    string  `json:"id"`
	URL   string  `json:"url"`
	SHA   string  `json:"sha256"`
	Type  string  `json:"type"`
	Mime  string  `json:"mime"`
	DuraS float64 `json:"duration_s"`
}

type channelState struct {
	mu       sync.Mutex
	wake     chan struct{}
	enabled  bool
	name     string
	items    []ChannelItem
	ffmpeg   string
	httpUp   bool
	bc       *broadcaster
	procStop context.CancelFunc
	sig      string // Signatur der aktuell aufbereiteten Items
	segs     []string
	printing bool
}

// setChannel wird von push.go aufgerufen, wenn der Server (= Webseite) neue Kanal-Einstellungen schickt.
func (a *App) setChannel(enabled bool, name string, items []ChannelItem) {
	a.ch.mu.Lock()
	changed := a.ch.enabled != enabled || a.ch.name != name || itemSig(items) != itemSig(a.ch.items)
	a.ch.enabled, a.ch.name, a.ch.items = enabled, name, items
	a.ch.mu.Unlock()
	if changed {
		// in Config spiegeln, damit es einen Neustart übersteht
		c := a.config()
		if c.ChannelEnabled != enabled || c.ChannelName != name {
			c.ChannelEnabled, c.ChannelName = enabled, name
			a.saveConfig(c)
		}
		select {
		case a.ch.wake <- struct{}{}:
		default:
		}
	}
}

// channelStatus liefert für die lokale Oberfläche, ob der TV-Sender an/aus/am-Starten ist.
func (a *App) channelStatus() map[string]any {
	a.ch.mu.Lock()
	defer a.ch.mu.Unlock()
	on := a.ch.enabled && a.ch.httpUp && a.ch.ffmpeg != "" && len(a.ch.segs) > 0
	return map[string]any{
		"enabled":  a.ch.enabled,
		"on":       on,
		"name":     a.ch.name,
		"printing": a.ch.printing,
	}
}

func itemSig(items []ChannelItem) string {
	ids := make([]string, 0, len(items))
	for _, it := range items {
		ids = append(ids, it.ID+":"+it.SHA)
	}
	sort.Strings(ids)
	return strings.Join(ids, ",")
}

func channelDir(a *App) string {
	d := filepath.Join(a.dir, "channel")
	_ = os.MkdirAll(filepath.Join(d, "seg"), 0o755)
	return d
}

// channelManager ist die zentrale Steuerschleife (eine Goroutine, aus main gestartet).
func (a *App) channelManager() {
	a.ch.wake = make(chan struct{}, 1)
	a.ch.bc = newBroadcaster()
	dir := channelDir(a)

	// Beim Start: zuletzt bekannte Einstellung übernehmen (bis der Server etwas Neues schickt)
	c := a.config()
	a.ch.mu.Lock()
	a.ch.enabled, a.ch.name = c.ChannelEnabled, c.ChannelName
	a.ch.mu.Unlock()

	var httpStarted bool
	var procCtx context.Context
	var procCancel context.CancelFunc

	tick := time.NewTicker(5 * time.Second)
	defer tick.Stop()
	for {
		a.ch.mu.Lock()
		enabled, name, items := a.ch.enabled, a.ch.name, append([]ChannelItem(nil), a.ch.items...)
		a.ch.mu.Unlock()

		if enabled {
			// ffmpeg sicherstellen (ggf. herunterladen)
			if a.ch.ffmpeg == "" {
				if p, err := a.ensureFFmpeg(); err != nil {
					log.Println("Kanal: ffmpeg nicht verfügbar:", err)
				} else {
					a.ch.ffmpeg = p
				}
			}
			// HTTP + DLNA einmalig starten
			if a.ch.ffmpeg != "" && !httpStarted {
				if err := a.startChannelHTTP(name); err != nil {
					log.Println("Kanal: HTTP-Start fehlgeschlagen:", err)
				} else {
					httpStarted = true
				}
			}
			// Medien aufbereiten, wenn sich die Items geändert haben
			if a.ch.ffmpeg != "" {
				sig := itemSig(items)
				if sig != a.ch.sig {
					if segs, err := a.prepareSegments(dir, items); err != nil {
						log.Println("Kanal: Medien aufbereiten:", err)
					} else {
						a.ch.segs = segs
						a.ch.sig = sig
						a.writePlaylist(dir)
					}
				}
			}
			// ffmpeg-Dauerprozess starten, wenn Segmente da sind
			if a.ch.ffmpeg != "" && len(a.ch.segs) > 0 && procCancel == nil {
				procCtx, procCancel = context.WithCancel(context.Background())
				go a.runChannelFFmpeg(procCtx, dir)
			}
		} else if procCancel != nil {
			procCancel()
			procCancel = nil
		}

		select {
		case <-a.ch.wake:
		case <-tick.C:
		}
		_ = procCtx
	}
}

// ---------------------------------------------------------------- Medien aufbereiten
func (a *App) prepareSegments(dir string, items []ChannelItem) ([]string, error) {
	c := a.config()
	var segs []string
	for _, it := range items {
		if it.Type != "" && it.Type != "video" {
			continue // nur Videos in den Kanal (Bilder könnten später als Standbild ergänzt werden)
		}
		seg := filepath.Join(dir, "seg", safeName(it.SHA)+".ts")
		if fileOK(seg) {
			segs = append(segs, seg)
			continue
		}
		raw := filepath.Join(dir, "seg", safeName(it.SHA)+".src")
		if err := a.download(c, it.URL, raw); err != nil {
			log.Println("Kanal: Download", it.ID, err)
			continue
		}
		if err := a.transcode(raw, seg); err != nil {
			log.Println("Kanal: Umwandeln", it.ID, err)
			_ = os.Remove(raw)
			continue
		}
		_ = os.Remove(raw)
		segs = append(segs, seg)
	}
	if len(segs) == 0 {
		return nil, fmt.Errorf("keine abspielbaren Videos")
	}
	return segs, nil
}

func (a *App) download(c Config, url, dest string) error {
	full := url
	if strings.HasPrefix(url, "/") {
		full = strings.TrimRight(cleanServer(c.ServerURL), "/") + url
	}
	req, err := http.NewRequest("GET", full, nil)
	if err != nil {
		return err
	}
	if c.ServerToken != "" {
		req.Header.Set("Authorization", "Bearer "+c.ServerToken)
	}
	resp, err := httpClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("HTTP %d", resp.StatusCode)
	}
	tmp := dest + ".part"
	f, err := os.Create(tmp)
	if err != nil {
		return err
	}
	if _, err := io.Copy(f, resp.Body); err != nil {
		f.Close()
		return err
	}
	f.Close()
	return os.Rename(tmp, dest)
}

// einheitliche MPEG-TS-Parameter, damit sich die Segmente nahtlos aneinanderreihen lassen
var tsArgs = []string{
	"-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=25",
	"-c:v", "libx264", "-profile:v", "baseline", "-level", "3.1", "-pix_fmt", "yuv420p", "-g", "50",
	"-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "128k",
	"-muxrate", "6000k", "-f", "mpegts",
}

func (a *App) transcode(src, dest string) error {
	tmp := dest + ".part"
	args := append([]string{"-y", "-i", src}, tsArgs...)
	args = append(args, tmp)
	if out, err := exec.Command(a.ch.ffmpeg, args...).CombinedOutput(); err != nil {
		return fmt.Errorf("%v: %s", err, tailStr(out, 300))
	}
	return os.Rename(tmp, dest)
}

// writePlaylist baut playlist.txt. Beim Drucken wird die Kamera (cam.ts) zwischen die Werbung gemischt.
func (a *App) writePlaylist(dir string) {
	a.ch.mu.Lock()
	segs := append([]string(nil), a.ch.segs...)
	printing := a.ch.printing
	a.ch.mu.Unlock()
	cam := filepath.Join(dir, "cam.ts")
	var b strings.Builder
	for i, s := range segs {
		fmt.Fprintf(&b, "file '%s'\n", filepath.ToSlash(s))
		if printing && fileOK(cam) && i%2 == 1 { // nach jeweils 2 Werbungen die Kamera zeigen
			fmt.Fprintf(&b, "file '%s'\n", filepath.ToSlash(cam))
		}
	}
	_ = os.WriteFile(filepath.Join(dir, "playlist.txt"), []byte(b.String()), 0o644)
}

// ---------------------------------------------------------------- Dauer-ffmpeg + Verteilung
func (a *App) runChannelFFmpeg(ctx context.Context, dir string) {
	for ctx.Err() == nil {
		pl := filepath.Join(dir, "playlist.txt")
		if !fileOK(pl) {
			time.Sleep(time.Second)
			continue
		}
		args := []string{"-hide_banner", "-loglevel", "error", "-re", "-stream_loop", "-1",
			"-f", "concat", "-safe", "0", "-i", pl, "-c", "copy", "-f", "mpegts", "pipe:1"}
		cmd := exec.CommandContext(ctx, a.ch.ffmpeg, args...)
		stdout, err := cmd.StdoutPipe()
		if err != nil {
			log.Println("Kanal ffmpeg pipe:", err)
			time.Sleep(2 * time.Second)
			continue
		}
		cmd.Stderr = log.Writer()
		if err := cmd.Start(); err != nil {
			log.Println("Kanal ffmpeg start:", err)
			time.Sleep(2 * time.Second)
			continue
		}
		buf := make([]byte, 32*1024)
		for {
			n, rerr := stdout.Read(buf)
			if n > 0 {
				a.ch.bc.write(buf[:n])
			}
			if rerr != nil {
				break
			}
		}
		_ = cmd.Wait()
		if ctx.Err() == nil {
			time.Sleep(time.Second) // neu starten
		}
	}
}

func (a *App) startChannelHTTP(name string) error {
	ensureFirewall() // best effort: Windows-Firewall für Port 8092 / SSDP öffnen
	ln, err := net.Listen("tcp", fmt.Sprintf("0.0.0.0:%d", channelPort))
	if err != nil {
		return err
	}
	mux := http.NewServeMux()
	mux.HandleFunc("/channel.ts", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "video/mpeg")
		w.Header().Set("transferMode.dlna.org", "Streaming")
		w.Header().Set("contentFeatures.dlna.org", "DLNA.ORG_PN=MPEG_TS_SD_EU;DLNA.ORG_OP=00;DLNA.ORG_FLAGS=01700000000000000000000000000000")
		fl, _ := w.(http.Flusher)
		ch := a.ch.bc.add()
		defer a.ch.bc.remove(ch)
		for {
			select {
			case <-r.Context().Done():
				return
			case b, ok := <-ch:
				if !ok {
					return
				}
				if _, err := w.Write(b); err != nil {
					return
				}
				if fl != nil {
					fl.Flush()
				}
			}
		}
	})
	a.registerDLNA(mux, name) // dlna.go
	go func() { _ = http.Serve(ln, mux) }()
	go a.ssdpResponder(name) // dlna.go
	go a.cameraLoop(channelDir(a))
	a.ch.mu.Lock()
	a.ch.httpUp = true
	a.ch.mu.Unlock()
	log.Printf("Schaufenster-Kanal läuft: http://%s:%d/channel.ts (IP %s)", primaryIP(), channelPort, primaryIP())
	return nil
}

// cameraLoop hält cam.ts aktuell: beim Drucken ~15 s Live-Aufnahme, sonst wird die Kamera nicht gezeigt.
func (a *App) cameraLoop(dir string) {
	cam := filepath.Join(dir, "cam.ts")
	for {
		info := a.printer.Info()
		printing := info.State == "printing" || info.State == "paused"
		a.ch.mu.Lock()
		was := a.ch.printing
		a.ch.printing = printing
		a.ch.mu.Unlock()

		if printing {
			url := a.config().StreamURL()
			if url != "" {
				tmp := cam + ".part"
				args := []string{"-y", "-hide_banner", "-loglevel", "error", "-t", "15", "-i", url}
				args = append(args, tsArgs...)
				args = append(args, tmp)
				if err := exec.Command(a.ch.ffmpeg, args...).Run(); err == nil {
					_ = os.Rename(tmp, cam)
				} else {
					_ = os.Remove(tmp)
				}
			}
			a.writePlaylist(dir)
			time.Sleep(10 * time.Second)
		} else {
			if was {
				_ = os.Remove(cam)
				a.writePlaylist(dir) // Kamera aus der Playlist nehmen
			}
			time.Sleep(5 * time.Second)
		}
	}
}

// ---------------------------------------------------------------- Hilfen
func fileOK(p string) bool { st, err := os.Stat(p); return err == nil && st.Size() > 0 }

func safeName(s string) string {
	if s == "" {
		return "x"
	}
	var b strings.Builder
	for _, r := range s {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '-' || r == '_' {
			b.WriteRune(r)
		}
	}
	if b.Len() == 0 {
		h := sha256.Sum256([]byte(s))
		return hex.EncodeToString(h[:8])
	}
	return b.String()
}

func cleanServer(s string) string {
	s = strings.TrimSpace(s)
	if s != "" && !strings.HasPrefix(s, "http") {
		s = "https://" + s
	}
	return s
}

func tailStr(b []byte, n int) string {
	if len(b) > n {
		b = b[len(b)-n:]
	}
	return strings.TrimSpace(string(b))
}

// primaryIP liefert die erste echte IPv4 (WLAN/LAN), die ein TV erreichen kann.
func primaryIP() string {
	ifaces, _ := net.Interfaces()
	for _, pref := range []bool{true, false} {
		for _, ifc := range ifaces {
			if ifc.Flags&net.FlagUp == 0 || ifc.Flags&net.FlagLoopback != 0 {
				continue
			}
			name := strings.ToLower(ifc.Name)
			isWifi := strings.Contains(name, "wl") || strings.Contains(name, "wi") || strings.Contains(name, "wlan")
			if pref && !isWifi {
				continue
			}
			addrs, _ := ifc.Addrs()
			for _, a := range addrs {
				if ipn, ok := a.(*net.IPNet); ok {
					ip4 := ipn.IP.To4()
					if ip4 != nil && !ip4.IsLoopback() && !ip4.IsLinkLocalUnicast() {
						return ip4.String()
					}
				}
			}
		}
	}
	return "127.0.0.1"
}

// ---------------------------------------------------------------- Broadcaster (ein Encode, viele TVs)
type broadcaster struct {
	mu      sync.Mutex
	clients map[chan []byte]struct{}
}

func newBroadcaster() *broadcaster { return &broadcaster{clients: map[chan []byte]struct{}{}} }

func (b *broadcaster) add() chan []byte {
	ch := make(chan []byte, 256)
	b.mu.Lock()
	b.clients[ch] = struct{}{}
	b.mu.Unlock()
	return ch
}

func (b *broadcaster) remove(ch chan []byte) {
	b.mu.Lock()
	if _, ok := b.clients[ch]; ok {
		delete(b.clients, ch)
		close(ch)
	}
	b.mu.Unlock()
}

func (b *broadcaster) write(p []byte) {
	cp := make([]byte, len(p))
	copy(cp, p)
	b.mu.Lock()
	for ch := range b.clients {
		select {
		case ch <- cp:
		default: // langsamer Client: Paket verwerfen (TV holt sich den Strom neu)
		}
	}
	b.mu.Unlock()
}

var httpClient = &http.Client{Timeout: 10 * time.Minute}

// ensureFFmpeg sucht ffmpeg (PATH, neben der EXE, im Konfigordner) und lädt es unter Windows
// beim ersten Mal automatisch herunter.
func (a *App) ensureFFmpeg() (string, error) {
	name := "ffmpeg"
	if runtime.GOOS == "windows" {
		name = "ffmpeg.exe"
	}
	// 1) neben der EXE / im Konfigordner
	exe, _ := os.Executable()
	cands := []string{
		filepath.Join(filepath.Dir(exe), name),
		filepath.Join(a.dir, "ffmpeg", name),
	}
	for _, c := range cands {
		if fileOK(c) {
			return c, nil
		}
	}
	// 2) im PATH
	if p, err := exec.LookPath(name); err == nil {
		return p, nil
	}
	// 3) herunterladen (nur Windows)
	if runtime.GOOS == "windows" {
		p, err := a.downloadFFmpeg()
		if err != nil {
			return "", err
		}
		return p, nil
	}
	return "", fmt.Errorf("ffmpeg nicht gefunden")
}

var _ = bufio.NewReader // bufio reserviert für spätere Nutzung
