// Package main exposes the embedded TorrServer engine through a small C ABI.
//
// It is built as a native shared library (c-shared) or static archive
// (c-archive) so a host application such as Kodi can run TorrServer inside its
// own process. This avoids spawning an executable, which Android 10+ forbids
// for files located in app private storage.
package main

/*
#include <stdlib.h>
*/
import "C"

import (
	"fmt"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
	"unsafe"

	"server"
	"server/log"
	"server/settings"
	"server/version"
)

var (
	runningMu sync.Mutex
	running   int32
)

//export torrserver_start
func torrserver_start(port C.int, dataDir *C.char, httpAuth C.int) *C.char {
	runningMu.Lock()
	defer runningMu.Unlock()

	if atomic.LoadInt32(&running) == 1 {
		return C.CString("server is already running")
	}

	p := int(port)
	if p <= 0 {
		p = 8090
	}
	portStr := strconv.Itoa(p)

	dir := ""
	if dataDir != nil {
		dir = C.GoString(dataDir)
	}
	if dir == "" {
		dir, _ = os.Getwd()
	}

	if err := os.MkdirAll(dir, 0o755); err != nil {
		return C.CString(fmt.Sprintf("failed to create data directory: %v", err))
	}

	ln, err := net.Listen("tcp", "127.0.0.1:"+portStr)
	if err != nil {
		return C.CString(fmt.Sprintf("port %s is already in use: %v", portStr, err))
	}
	_ = ln.Close()

	settings.Embedded = true
	settings.Path = dir
	settings.HttpAuth = httpAuth != 0
	log.Init(filepath.Join(dir, "torrserver.log"), filepath.Join(dir, "web.log"))

	settings.Args = &settings.ExecArgs{
		Port:     portStr,
		Path:     dir,
		RDB:      false,
		SearchWA: true,
		HttpAuth: httpAuth != 0,
	}

	if err := server.Start(); err != nil {
		return C.CString(err.Error())
	}

	atomic.StoreInt32(&running, 1)
	go func() {
		defer atomic.StoreInt32(&running, 0)
		server.WaitServer()
	}()

	return C.CString("")
}

//export torrserver_stop
func torrserver_stop() *C.char {
	runningMu.Lock()
	defer runningMu.Unlock()

	if atomic.LoadInt32(&running) == 0 {
		return C.CString("")
	}

	done := make(chan struct{})
	go func() {
		server.Stop()
		close(done)
	}()

	select {
	case <-done:
		atomic.StoreInt32(&running, 0)
		return C.CString("")
	case <-time.After(5 * time.Second):
		atomic.StoreInt32(&running, 0)
		return C.CString("server shutdown timed out")
	}
}

//export torrserver_is_running
func torrserver_is_running() C.int {
	if atomic.LoadInt32(&running) == 1 {
		return 1
	}
	return 0
}

//export torrserver_version
func torrserver_version() *C.char {
	return C.CString(version.Version)
}

//export torrserver_free_string
func torrserver_free_string(p *C.char) {
	if p != nil {
		C.free(unsafe.Pointer(p))
	}
}

func main() {}
