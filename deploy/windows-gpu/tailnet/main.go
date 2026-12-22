// gpu-share puts this machine on your tailnet for as long as it runs, using
// Tailscale's tsnet library, and passes ssh connections to the local OpenSSH
// server. No Tailscale app, service or tray icon is needed.
package main

import (
	"context"
	"flag"
	"io"
	"log"
	"net"

	"tailscale.com/tsnet"
)

func main() {
	name := flag.String("name", "gpu-laptop", "machine name on the tailnet")
	dir := flag.String("dir", "", "folder that keeps the login")
	flag.Parse()

	// The login link is printed here the first time; the login is then kept in dir.
	srv := &tsnet.Server{Hostname: *name, Dir: *dir, UserLogf: log.Printf}
	defer srv.Close()
	ln, err := srv.Listen("tcp", ":22")
	if err != nil {
		log.Fatal(err)
	}
	// Waits here until the login is done. The icon's window looks for this line.
	if _, err := srv.Up(context.Background()); err != nil {
		log.Fatal(err)
	}
	log.Print("online")
	for {
		conn, err := ln.Accept()
		if err != nil {
			log.Fatal(err)
		}
		go forward(conn)
	}
}

func forward(remote net.Conn) {
	defer remote.Close()
	local, err := net.Dial("tcp", "127.0.0.1:22")
	if err != nil {
		log.Print(err)
		return
	}
	defer local.Close()
	done := make(chan struct{}, 2)
	pipe := func(dst, src net.Conn) {
		io.Copy(dst, src)
		if half, ok := dst.(interface{ CloseWrite() error }); ok {
			half.CloseWrite() // the other side may still be sending
		}
		done <- struct{}{}
	}
	go pipe(local, remote)
	go pipe(remote, local)
	<-done
	<-done
}
