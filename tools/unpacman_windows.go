// The portable launcher's only job is to start the bundled reader without a console.
package main

import (
	"crypto/sha256"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"unsafe"
)

const createNoWindow = 0x08000000

func launch() error {
	executable, err := os.Executable()
	if err != nil {
		return err
	}
	root := filepath.Dir(executable)
	python := filepath.Join(root, "runtime", "python.exe")
	if _, err := os.Stat(python); err != nil {
		return fmt.Errorf("In File Explorer, use Extract All on the ZIP. Then open Unpacman.exe from the extracted folder.")
	}

	// Windows mutexes are owned by a thread. Hold this one until the Python
	// launcher has started or found the server, even if the icon is clicked twice.
	runtime.LockOSThread()
	defer runtime.UnlockOSThread()
	kernel := syscall.NewLazyDLL("kernel32.dll")
	name, _ := syscall.UTF16PtrFromString(fmt.Sprintf("Local\\Unpacman-%x", sha256.Sum256(
		[]byte(strings.ToLower(root)))))
	mutex, _, err := kernel.NewProc("CreateMutexW").Call(0, 0, uintptr(unsafe.Pointer(name)))
	if mutex == 0 {
		return fmt.Errorf("Could not coordinate the app launch: %w", err)
	}
	defer syscall.CloseHandle(syscall.Handle(mutex))
	state, err := syscall.WaitForSingleObject(syscall.Handle(mutex), 120_000)
	// An abandoned mutex (0x80) is acquired too. The previous launcher quit.
	if err != nil || (state != syscall.WAIT_OBJECT_0 && state != 0x80) {
		return fmt.Errorf("Another Unpacman window is starting. Try again in a moment.")
	}
	defer kernel.NewProc("ReleaseMutex").Call(mutex)

	args := append([]string{"-X", "utf8", "-B", "-m", "deslopify.app", "--app"}, os.Args[1:]...)
	cmd := exec.Command(python, args...)
	cmd.Dir = root
	cmd.Env = append(os.Environ(), "ATELIER_ROOT="+root, "UNPACMAN_PORTABLE=1")
	cmd.SysProcAttr = &syscall.SysProcAttr{CreationFlags: createNoWindow}
	output, err := cmd.CombinedOutput()
	if err == nil {
		return nil
	}
	detail := strings.TrimSpace(string(output))
	if detail == "" {
		detail = err.Error()
	}
	return fmt.Errorf("Could not open Unpacman. Make sure the extracted folder is writable.\n\n%s", detail)
}

func main() {
	if err := launch(); err != nil {
		user := syscall.NewLazyDLL("user32.dll")
		title, _ := syscall.UTF16PtrFromString("Unpacman")
		message, _ := syscall.UTF16PtrFromString(strings.ReplaceAll(err.Error(), "\x00", ""))
		user.NewProc("MessageBoxW").Call(0, uintptr(unsafe.Pointer(message)),
			uintptr(unsafe.Pointer(title)), 0x10) // MB_OK | MB_ICONERROR
		os.Exit(1)
	}
}
