//go:build windows

package main

import (
	"log"
	"os"
	"os/exec"
	"strconv"
	"syscall"
)

// ensureFirewall legt (sofern möglich) eine Windows-Firewall-Ausnahme an, damit der Fernseher
// unsere Geräte-Beschreibung (Port 8092) und die SSDP-Suche (UDP 1900) erreichen darf.
// Hinweis: netsh braucht Administratorrechte. Läuft der Druckmonitor ohne Adminrechte, schlägt das
// still fehl – dann muss die App einmalig in der Windows-Firewall freigegeben werden
// (Windows fragt beim ersten Start meist von selbst „zulassen?").
func ensureFirewall() {
	exe, err := os.Executable()
	if err != nil {
		return
	}
	name := "Druckmonitor Schaufenster-Kanal"
	run := func(args ...string) {
		cmd := exec.Command("netsh", args...)
		cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		_ = cmd.Run()
	}
	// Alte Regeln entfernen (idempotent), dann neu anlegen.
	run("advfirewall", "firewall", "delete", "rule", "name="+name)
	run("advfirewall", "firewall", "delete", "rule", "name="+name+" (TCP)")
	run("advfirewall", "firewall", "delete", "rule", "name="+name+" (UDP 1900)")
	run("advfirewall", "firewall", "add", "rule", "name="+name,
		"dir=in", "action=allow", "program="+exe, "enable=yes", "profile=any")
	run("advfirewall", "firewall", "add", "rule", "name="+name+" (TCP)",
		"dir=in", "action=allow", "protocol=TCP", "localport="+strconv.Itoa(channelPort))
	run("advfirewall", "firewall", "add", "rule", "name="+name+" (UDP 1900)",
		"dir=in", "action=allow", "protocol=UDP", "localport=1900")
	log.Println("Kanal: Firewall-Freigabe versucht (benötigt Adminrechte; sonst in der Windows-Firewall freigeben)")
}
