//go:build !windows

package main

// Auf Nicht-Windows-Systemen gibt es keine Windows-Firewall-Freigabe.
func ensureFirewall() {}
