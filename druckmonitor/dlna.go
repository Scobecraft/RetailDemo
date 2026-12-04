// dlna.go – DLNA/UPnP-Medienserver, damit der Fernseher den „Schaufenster-Kanal" unter
// „Quellen → Netzwerk/Medienserver" findet. Minimal gehalten: ein einziges Video-Objekt (der Live-Kanal).
package main

import (
	"archive/zip"
	"crypto/rand"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func (a *App) dlnaUUID() string {
	p := filepath.Join(channelDir(a), "uuid")
	if b, err := os.ReadFile(p); err == nil && len(b) >= 36 {
		return strings.TrimSpace(string(b))
	}
	b := make([]byte, 16)
	_, _ = rand.Read(b)
	b[6] = (b[6] & 0x0f) | 0x40
	b[8] = (b[8] & 0x3f) | 0x80
	u := fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
	_ = os.WriteFile(p, []byte(u), 0o644)
	return u
}

func xmlEscape(s string) string {
	r := strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", "\"", "&quot;", "'", "&apos;")
	return r.Replace(s)
}

const dlnaProtocol = "http-get:*:video/mpeg:DLNA.ORG_PN=MPEG_TS_SD_EU_ISO;DLNA.ORG_OP=00;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000"

func (a *App) registerDLNA(mux *http.ServeMux, name string) {
	uuid := a.dlnaUUID()
	descXML := func() string {
		return `<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<device>
<deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
<friendlyName>` + xmlEscape(name) + `</friendlyName>
<manufacturer>Druckmonitor</manufacturer><manufacturerURL>https://retaildemo</manufacturerURL>
<modelDescription>Schaufenster-Kanal</modelDescription><modelName>Schaufenster-Kanal</modelName>
<modelNumber>1</modelNumber><serialNumber>1</serialNumber>
<UDN>uuid:` + uuid + `</UDN>
<dlna:X_DLNADOC xmlns:dlna="urn:schemas-dlna-org:device-1-0">DMS-1.50</dlna:X_DLNADOC>
<serviceList>
<service><serviceType>urn:schemas-upnp-org:service:ContentDirectory:1</serviceType>
<serviceId>urn:upnp-org:serviceId:ContentDirectory</serviceId>
<SCPDURL>/dlna/cd.xml</SCPDURL><controlURL>/dlna/control</controlURL><eventSubURL>/dlna/event</eventSubURL></service>
<service><serviceType>urn:schemas-upnp-org:service:ConnectionManager:1</serviceType>
<serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>
<SCPDURL>/dlna/cm.xml</SCPDURL><controlURL>/dlna/cm_control</controlURL><eventSubURL>/dlna/cm_event</eventSubURL></service>
</serviceList></device></root>`
	}

	mux.HandleFunc("/dlna/desc.xml", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/xml; charset=\"utf-8\"")
		_, _ = io.WriteString(w, descXML())
	})
	mux.HandleFunc("/dlna/cd.xml", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/xml; charset=\"utf-8\"")
		_, _ = io.WriteString(w, contentDirectorySCPD)
	})
	mux.HandleFunc("/dlna/cm.xml", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/xml; charset=\"utf-8\"")
		_, _ = io.WriteString(w, connectionManagerSCPD)
	})

	// ContentDirectory-Steuerung (SOAP). Wir beantworten nur Browse mit genau einem Video-Objekt.
	mux.HandleFunc("/dlna/control", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(io.LimitReader(r.Body, 1<<20))
		action := r.Header.Get("SOAPAction")
		req := string(body)
		ip := localAddrFor(r)
		res := fmt.Sprintf("http://%s:%d/channel.ts", ip, channelPort)
		title := xmlEscape(name)
		if strings.Contains(action, "GetSortCapabilities") {
			soap(w, "GetSortCapabilities", "<SortCaps></SortCaps>")
			return
		}
		if strings.Contains(action, "GetSearchCapabilities") {
			soap(w, "GetSearchCapabilities", "<SearchCaps></SearchCaps>")
			return
		}
		if strings.Contains(action, "GetSystemUpdateID") {
			soap(w, "GetSystemUpdateID", "<Id>1</Id>")
			return
		}
		if !strings.Contains(action, "Browse") {
			soap(w, "Browse", "")
			return
		}
		// Metadaten vs. Kinder; für Root (0) immer das eine Video liefern
		item := `<item id="1" parentID="0" restricted="1">` +
			`<dc:title>` + title + `</dc:title>` +
			`<upnp:class>object.item.videoItem.videoBroadcast</upnp:class>` +
			`<res protocolInfo="` + dlnaProtocol + `">` + xmlEscape(res) + `</res>` +
			`</item>`
		meta := strings.Contains(req, "BrowseMetadata")
		var didlInner, num string
		if meta && !strings.Contains(req, "<ObjectID>1</ObjectID>") {
			didlInner = `<container id="0" parentID="-1" restricted="1" childCount="1">` +
				`<dc:title>` + title + `</dc:title><upnp:class>object.container.storageFolder</upnp:class></container>`
			num = "1"
		} else if meta {
			didlInner, num = item, "1"
		} else {
			didlInner, num = item, "1" // DirectChildren von Root
		}
		didl := `<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" ` +
			`xmlns:dc="http://purl.org/dc/elements/1.1/" ` +
			`xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" ` +
			`xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/">` + didlInner + `</DIDL-Lite>`
		out := "<Result>" + xmlEscape(didl) + "</Result>" +
			"<NumberReturned>" + num + "</NumberReturned><TotalMatches>" + num + "</TotalMatches><UpdateID>1</UpdateID>"
		soap(w, "Browse", out)
	})

	// ConnectionManager minimal
	mux.HandleFunc("/dlna/cm_control", func(w http.ResponseWriter, r *http.Request) {
		soap(w, "GetProtocolInfo", "<Source>"+xmlEscape(dlnaProtocol)+"</Source><Sink></Sink>")
	})
}

func soap(w http.ResponseWriter, action, inner string) {
	w.Header().Set("Content-Type", "text/xml; charset=\"utf-8\"")
	ns := "urn:schemas-upnp-org:service:ContentDirectory:1"
	if action == "GetProtocolInfo" {
		ns = "urn:schemas-upnp-org:service:ConnectionManager:1"
	}
	_, _ = io.WriteString(w, `<?xml version="1.0"?>`+
		`<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">`+
		`<s:Body><u:`+action+`Response xmlns:u="`+ns+`">`+inner+`</u:`+action+`Response></s:Body></s:Envelope>`)
}

// localAddrFor ermittelt die IP, über die der TV uns erreicht hat (für die res-URL).
func localAddrFor(r *http.Request) string {
	if la, ok := r.Context().Value(http.LocalAddrContextKey).(net.Addr); ok {
		if h, _, err := net.SplitHostPort(la.String()); err == nil && h != "" && h != "0.0.0.0" {
			return h
		}
	}
	return primaryIP()
}

// ---------------------------------------------------------------- SSDP (Auffinden im Netzwerk)
//
// Wichtig: Ein PC hat oft mehrere Netzwerkkarten (WLAN + evtl. virtuelle Adapter von Hyper-V,
// VMware, VirtualBox, Docker …). Ging die SSDP-Ankündigung nur über die „Standard"-Karte, landete
// sie womöglich auf einem virtuellen Adapter – der Fernseher sah uns dann nicht, obwohl er z. B.
// Sonos findet. Deshalb kündigen wir auf JEDER echten Karte an und antworten dort, wo gefragt wurde.

type mcastIf struct {
	iface net.Interface
	ip    string
}

// multicastIfaces liefert alle aktiven Netzwerkkarten mit IPv4, die Multicast können (keine Loopback-).
func multicastIfaces() []mcastIf {
	var out []mcastIf
	ifaces, _ := net.Interfaces()
	for _, ifc := range ifaces {
		if ifc.Flags&net.FlagUp == 0 || ifc.Flags&net.FlagLoopback != 0 || ifc.Flags&net.FlagMulticast == 0 {
			continue
		}
		addrs, _ := ifc.Addrs()
		for _, ad := range addrs {
			if ipn, ok := ad.(*net.IPNet); ok {
				ip4 := ipn.IP.To4()
				if ip4 != nil && !ip4.IsLoopback() && !ip4.IsLinkLocalUnicast() {
					out = append(out, mcastIf{ifc, ip4.String()})
					break
				}
			}
		}
	}
	return out
}

func (a *App) ssdpResponder(name string) {
	uuid := a.dlnaUUID()
	group := &net.UDPAddr{IP: net.IPv4(239, 255, 255, 250), Port: 1900}
	targets := []string{
		"upnp:rootdevice",
		"urn:schemas-upnp-org:device:MediaServer:1",
		"urn:schemas-upnp-org:service:ContentDirectory:1",
		"urn:schemas-upnp-org:service:ConnectionManager:1",
		"uuid:" + uuid,
	}
	usnFor := func(nt string) string {
		if nt == "uuid:"+uuid {
			return nt
		}
		return "uuid:" + uuid + "::" + nt
	}
	locFor := func(ip string) string { return fmt.Sprintf("http://%s:%d/dlna/desc.xml", ip, channelPort) }

	ifaces := multicastIfaces()
	if len(ifaces) == 0 {
		log.Println("SSDP: keine passende Netzwerkkarte gefunden")
		return
	}

	// Empfangen: pro Netzwerkkarte dem Multicast beitreten und M-SEARCH beantworten.
	for _, ni := range ifaces {
		go a.ssdpListen(ni, group, targets, usnFor, locFor)
	}

	// Senden: „alive" regelmäßig über jede Netzwerkkarte ankündigen (mit der dortigen IP als LOCATION).
	announce := func() {
		for _, ni := range ifaces {
			out, err := net.DialUDP("udp4", &net.UDPAddr{IP: net.ParseIP(ni.ip)}, group)
			if err != nil {
				continue
			}
			for _, nt := range targets {
				msg := "NOTIFY * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nCACHE-CONTROL: max-age=1800\r\n" +
					"LOCATION: " + locFor(ni.ip) + "\r\nNT: " + nt + "\r\nNTS: ssdp:alive\r\n" +
					"SERVER: Druckmonitor/1 UPnP/1.0 DMS/1.0\r\nUSN: " + usnFor(nt) + "\r\n\r\n"
				_, _ = out.Write([]byte(msg))
			}
			out.Close()
		}
	}
	// Beim Start mehrmals schnell ankündigen (damit der TV uns gleich findet), danach regelmäßig.
	for i := 0; i < 3; i++ {
		announce()
		time.Sleep(time.Second)
	}
	for {
		announce()
		time.Sleep(30 * time.Second)
	}
}

func (a *App) ssdpListen(ni mcastIf, group *net.UDPAddr, targets []string, usnFor, locFor func(string) string) {
	iface := ni.iface
	conn, err := net.ListenMulticastUDP("udp4", &iface, group)
	if err != nil {
		return
	}
	_ = conn.SetReadBuffer(1 << 20)
	buf := make([]byte, 2048)
	for {
		n, src, err := conn.ReadFromUDP(buf)
		if err != nil {
			return
		}
		req := string(buf[:n])
		if !strings.HasPrefix(req, "M-SEARCH") {
			continue
		}
		st := headerVal(req, "ST")
		var match []string
		if st == "ssdp:all" || st == "" {
			match = targets
		} else {
			for _, t := range targets {
				if t == st {
					match = []string{t}
				}
			}
		}
		if len(match) == 0 {
			continue
		}
		out, e := net.DialUDP("udp4", &net.UDPAddr{IP: net.ParseIP(ni.ip)}, src)
		if e != nil {
			continue
		}
		for _, nt := range match {
			resp := "HTTP/1.1 200 OK\r\nCACHE-CONTROL: max-age=1800\r\nEXT:\r\n" +
				"LOCATION: " + locFor(ni.ip) + "\r\nST: " + nt + "\r\n" +
				"SERVER: Druckmonitor/1 UPnP/1.0 DMS/1.0\r\nUSN: " + usnFor(nt) + "\r\n\r\n"
			_, _ = out.Write([]byte(resp))
		}
		out.Close()
	}
}

func headerVal(req, key string) string {
	for _, line := range strings.Split(req, "\r\n") {
		if i := strings.Index(line, ":"); i > 0 && strings.EqualFold(strings.TrimSpace(line[:i]), key) {
			return strings.Trim(strings.TrimSpace(line[i+1:]), "\"")
		}
	}
	return ""
}

// ---------------------------------------------------------------- ffmpeg automatisch laden (Windows)
func (a *App) downloadFFmpeg() (string, error) {
	dstDir := filepath.Join(a.dir, "ffmpeg")
	_ = os.MkdirAll(dstDir, 0o755)
	dst := filepath.Join(dstDir, "ffmpeg.exe")
	log.Println("Kanal: lade ffmpeg herunter …")
	url := "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
	resp, err := httpClient.Get(url)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return "", fmt.Errorf("Download HTTP %d", resp.StatusCode)
	}
	tmp := filepath.Join(dstDir, "ffmpeg.zip")
	f, err := os.Create(tmp)
	if err != nil {
		return "", err
	}
	if _, err := io.Copy(f, resp.Body); err != nil {
		f.Close()
		return "", err
	}
	f.Close()
	defer os.Remove(tmp)

	zr, err := zip.OpenReader(tmp)
	if err != nil {
		return "", err
	}
	defer zr.Close()
	for _, zf := range zr.File {
		if strings.HasSuffix(strings.ToLower(zf.Name), "/bin/ffmpeg.exe") || strings.HasSuffix(strings.ToLower(zf.Name), "\\bin\\ffmpeg.exe") {
			rc, err := zf.Open()
			if err != nil {
				return "", err
			}
			out, err := os.Create(dst)
			if err != nil {
				rc.Close()
				return "", err
			}
			_, err = io.Copy(out, rc)
			rc.Close()
			out.Close()
			if err != nil {
				return "", err
			}
			log.Println("Kanal: ffmpeg bereit:", dst)
			return dst, nil
		}
	}
	return "", fmt.Errorf("ffmpeg.exe nicht im Archiv gefunden")
}

const contentDirectorySCPD = `<?xml version="1.0"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<actionList>
<action><name>Browse</name><argumentList>
<argument><name>ObjectID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_ObjectID</relatedStateVariable></argument>
<argument><name>BrowseFlag</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_BrowseFlag</relatedStateVariable></argument>
<argument><name>Filter</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Filter</relatedStateVariable></argument>
<argument><name>StartingIndex</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Index</relatedStateVariable></argument>
<argument><name>RequestedCount</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
<argument><name>SortCriteria</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SortCriteria</relatedStateVariable></argument>
<argument><name>Result</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Result</relatedStateVariable></argument>
<argument><name>NumberReturned</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
<argument><name>TotalMatches</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
<argument><name>UpdateID</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_UpdateID</relatedStateVariable></argument>
</argumentList></action>
<action><name>GetSortCapabilities</name><argumentList><argument><name>SortCaps</name><direction>out</direction><relatedStateVariable>SortCapabilities</relatedStateVariable></argument></argumentList></action>
<action><name>GetSearchCapabilities</name><argumentList><argument><name>SearchCaps</name><direction>out</direction><relatedStateVariable>SearchCapabilities</relatedStateVariable></argument></argumentList></action>
<action><name>GetSystemUpdateID</name><argumentList><argument><name>Id</name><direction>out</direction><relatedStateVariable>SystemUpdateID</relatedStateVariable></argument></argumentList></action>
</actionList>
<serviceStateTable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_ObjectID</name><dataType>string</dataType></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_BrowseFlag</name><dataType>string</dataType><allowedValueList><allowedValue>BrowseMetadata</allowedValue><allowedValue>BrowseDirectChildren</allowedValue></allowedValueList></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_Filter</name><dataType>string</dataType></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_Index</name><dataType>ui4</dataType></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_Count</name><dataType>ui4</dataType></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_SortCriteria</name><dataType>string</dataType></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_Result</name><dataType>string</dataType></stateVariable>
<stateVariable sendEvents="no"><name>A_ARG_TYPE_UpdateID</name><dataType>ui4</dataType></stateVariable>
<stateVariable sendEvents="yes"><name>SystemUpdateID</name><dataType>ui4</dataType></stateVariable>
<stateVariable sendEvents="no"><name>SortCapabilities</name><dataType>string</dataType></stateVariable>
<stateVariable sendEvents="no"><name>SearchCapabilities</name><dataType>string</dataType></stateVariable>
</serviceStateTable></scpd>`

const connectionManagerSCPD = `<?xml version="1.0"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<actionList><action><name>GetProtocolInfo</name><argumentList>
<argument><name>Source</name><direction>out</direction><relatedStateVariable>SourceProtocolInfo</relatedStateVariable></argument>
<argument><name>Sink</name><direction>out</direction><relatedStateVariable>SinkProtocolInfo</relatedStateVariable></argument>
</argumentList></action></actionList>
<serviceStateTable>
<stateVariable sendEvents="yes"><name>SourceProtocolInfo</name><dataType>string</dataType></stateVariable>
<stateVariable sendEvents="yes"><name>SinkProtocolInfo</name><dataType>string</dataType></stateVariable>
</serviceStateTable></scpd>`
