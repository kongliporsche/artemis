package main

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"time"

	"github.com/danielpaulus/go-ios/ios"
	"github.com/danielpaulus/go-ios/ios/display"
	"github.com/danielpaulus/go-ios/ios/hid"
	"github.com/google/uuid"
	"gvisor.dev/gvisor/pkg/tcpip/adapters/gonet"
	"gvisor.dev/gvisor/pkg/tcpip/network/ipv6"
)

type pixelPoint struct{ x, y int }
type pixelSize struct{ width, height int }

type inputDevice struct {
	device        ios.DeviceEntry
	width, height int
	display       portraitDisplay
}

func touch(ctx context.Context, run runDeviceCommand, id string, from, to pixelPoint, duration time.Duration, expected *pixelSize, displayKey string) error {
	return withDeviceInput(ctx, run, id, expected, displayKey, func(ctx context.Context, dev inputDevice) error {
		panel := func(p pixelPoint) hid.Point {
			return dev.display.panelPoint(p)
		}
		input, err := newDisplayTouch(dev.device, dev.display.DisplayID)
		if err != nil {
			return fmt.Errorf("open device touch service: %w", err)
		}
		defer input.Close()
		return performTouch(ctx, input, panel(from), panel(to), duration, from != to)
	}, from, to)
}

func tapRepeated(ctx context.Context, run runDeviceCommand, id string, point pixelPoint, duration time.Duration, times int, delay time.Duration, expected *pixelSize, displayKey string) error {
	return withDeviceInput(ctx, run, id, expected, displayKey, func(ctx context.Context, dev inputDevice) error {
		input, err := newDisplayTouch(dev.device, dev.display.DisplayID)
		if err != nil {
			return fmt.Errorf("open device touch service: %w", err)
		}
		defer input.Close()
		p := dev.display.panelPoint(point)
		for i := 0; i < times; i++ {
			if i > 0 {
				if err := wait(ctx, delay); err != nil {
					return fmt.Errorf("tap sequence may be incomplete: %w", err)
				}
			}
			if err := performTouch(ctx, input, p, p, duration, false); err != nil {
				return err
			}
		}
		current, err := readPortraitDisplay(ctx, run, id)
		if err != nil || current.key() != dev.display.key() {
			return errors.New("iPhone display changed during tap sequence; outcome uncertain")
		}
		return nil
	}, point)
}

func withDeviceInput(ctx context.Context, run runDeviceCommand, id string, expected *pixelSize, displayKey string, action func(context.Context, inputDevice) error, points ...pixelPoint) error {
	dev, err := readyDevice(ctx, run, id)
	if err != nil {
		return err
	}
	if err := requireUnlocked(ctx, run, id); err != nil {
		return err
	}
	d, err := readPortraitDisplay(ctx, run, id)
	if err != nil {
		return err
	}
	width, height := d.size()
	if (displayKey != "" && displayKey != d.key()) || (expected != nil && (expected.width != width || expected.height != height)) {
		return fmt.Errorf("iPhone display changed since screenshot; capture a new screenshot before sending input")
	}
	for _, p := range points {
		if p.x >= width || p.y >= height {
			return fmt.Errorf("touch coordinates are outside the %dx%d display", width, height)
		}
	}
	entry, err := findUSBDevice(dev)
	if err != nil {
		return err
	}
	return withInputStream(ctx, entry, d.DisplayID, func(ctx context.Context, entry ios.DeviceEntry) error {
		current, err := readPortraitDisplay(ctx, run, id)
		if err != nil {
			return err
		}
		if current.key() != d.key() {
			return errors.New("iPhone display changed before input; capture a new screenshot")
		}
		return action(ctx, inputDevice{entry, width, height, d})
	})
}

type portraitDisplay struct {
	DisplayID                                             int
	UniqueID                                              string `json:"uniqueId"`
	Primary                                               bool
	Active                                                *bool
	External                                              bool
	Type                                                  json.RawMessage
	NativeSize                                            [2]int
	Bounds                                                [2][2]float64
	PointScale                                            float64
	NativeOrientation, CurrentOrientation, BacklightState string
	multiple                                              bool
}

func (d portraitDisplay) size() (int, int) {
	w, h := int(d.Bounds[1][0]), int(d.Bounds[1][1])
	if w <= 0 || h <= 0 {
		w, h = d.NativeSize[0], d.NativeSize[1]
	}
	if d.CurrentOrientation == "rot90" || d.CurrentOrientation == "rot270" {
		w, h = h, w
	}
	return w, h
}

func (d portraitDisplay) key() string {
	w, h := d.size()
	return fmt.Sprintf("%s:%d:%s:%s:%dx%d", d.UniqueID, d.DisplayID, d.NativeOrientation, d.CurrentOrientation, w, h)
}

func rotation(s string) (int, bool) {
	switch s {
	case "rot0":
		return 0, true
	case "rot90":
		return 1, true
	case "rot180":
		return 2, true
	case "rot270":
		return 3, true
	}
	return 0, false
}

func (d portraitDisplay) panelPoint(p pixelPoint) hid.Point {
	w, h := d.size()
	native, _ := rotation(d.NativeOrientation)
	current, _ := rotation(d.CurrentOrientation)
	switch (native + current) % 4 {
	case 1:
		p.x, p.y, w, h = p.y, w-1-p.x, h, w
	case 2:
		p.x, p.y = w-1-p.x, h-1-p.y
	case 3:
		p.x, p.y, w, h = h-1-p.y, p.x, h, w
	}
	return hid.Point{X: pixelCenter(p.x, w), Y: pixelCenter(p.y, h)}
}

func readPortraitDisplay(ctx context.Context, run runDeviceCommand, id string) (portraitDisplay, error) {
	raw, err := run(ctx, "device", "info", "displays", "--device", id,
		"--json-output", "-", "--quiet", "--timeout", "5")
	if err != nil {
		return portraitDisplay{}, err
	}
	var screen struct {
		Result struct {
			Displays       []portraitDisplay
			BacklightState string
		}
	}
	if err := json.Unmarshal(raw, &screen); err != nil {
		return portraitDisplay{}, fmt.Errorf("read device display: %w", err)
	}
	var candidates []portraitDisplay
	var unknown bool
	own := 0
	for _, display := range screen.Result.Displays {
		if display.BacklightState == "" {
			display.BacklightState = screen.Result.BacklightState
		}
		if display.External || (len(display.Type) > 0 && string(display.Type) != "null" &&
			string(display.Type) != `"integrated"` && string(display.Type) != `"unknown"` &&
			!isIntegratedDisplay(display.Type)) {
			continue
		}
		own++
		if display.Active != nil && *display.Active {
			candidates = append(candidates, display)
		} else if display.Active == nil {
			switch display.BacklightState {
			case "activeOn", "activeDimmed":
				candidates = append(candidates, display)
			case "off", "inactiveOn":
			default:
				unknown = true
			}
		}
	}
	if len(candidates) != 1 || unknown {
		return portraitDisplay{}, errors.New("requires exactly one active iPhone display")
	}
	d := candidates[0]
	d.multiple = own > 1
	if d.multiple && d.UniqueID == "" {
		return portraitDisplay{}, errors.New("multiple iPhone displays require unique display identifiers")
	}
	if _, ok := rotation(d.NativeOrientation); !ok {
		return portraitDisplay{}, errors.New("unknown iPhone display native orientation")
	}
	if _, ok := rotation(d.CurrentOrientation); !ok || d.DisplayID <= 0 {
		return portraitDisplay{}, errors.New("unknown iPhone display orientation or ID")
	}
	if d.BacklightState != "activeOn" && d.BacklightState != "activeDimmed" &&
		!(d.BacklightState == "" && d.Active != nil && *d.Active) {
		return portraitDisplay{}, errors.New("requires the iPhone display to be awake")
	}
	w, h := d.size()
	if w <= 0 || h <= 0 {
		return portraitDisplay{}, errors.New("iPhone display has invalid dimensions")
	}
	return d, nil
}

func isIntegratedDisplay(raw json.RawMessage) bool {
	var kind map[string]json.RawMessage
	if json.Unmarshal(raw, &kind) != nil || len(kind) != 1 {
		return false
	}
	_, integrated := kind["integrated"]
	_, unknown := kind["unknown"]
	return integrated || unknown
}

type displayTouch struct {
	send    func([]byte, uint64) error
	close   func() error
	surface uint64
	start   time.Time
	down    bool
	last    hid.Point
}

func newDisplayTouch(entry ios.DeviceEntry, displayID int) (*displayTouch, error) {
	conn, err := ios.ConnectToXpcServiceTunnelIface(entry, "com.apple.coredevice.hid.universalhidservice")
	if err != nil {
		return nil, err
	}
	return &displayTouch{
		surface: touchSurface(displayID), start: time.Now(), close: conn.Close,
		send: func(data []byte, surface uint64) error {
			return conn.Send(keyboardMessage("send", map[string]any{"_0": data, "_1": surface}))
		},
	}, nil
}

func touchSurface(displayID int) uint64 { return uint64(256 + displayID) }

func (t *displayTouch) report(p hid.Point, down bool) error {
	data := make([]byte, 58)
	data[0], data[1], data[2], data[3], data[40] = 9, 1, 5, 2, 2
	if down {
		data[3] = 0xc2
	}
	binary.LittleEndian.PutUint16(data[4:6], p.X)
	binary.LittleEndian.PutUint16(data[6:8], p.Y)
	var timestamp [8]byte
	binary.LittleEndian.PutUint64(timestamp[:], uint64(time.Since(t.start).Nanoseconds())/125*3)
	copy(data[44:50], timestamp[:6])
	if err := t.send(data, t.surface); err != nil {
		return err
	}
	t.down, t.last = down, p
	return nil
}

func (t *displayTouch) TouchDown(p hid.Point) error { return t.report(p, true) }
func (t *displayTouch) TouchUp(p hid.Point) error   { return t.report(p, false) }
func (t *displayTouch) Close() error {
	var err error
	if t.down {
		err = t.TouchUp(t.last)
	}
	return errors.Join(err, t.close())
}

func findUSBDevice(dev device) (ios.DeviceEntry, error) {
	if dev.udid == "" {
		return ios.DeviceEntry{}, errors.New("CoreDevice did not provide a USB identifier")
	}
	entries, err := ios.ListDevices()
	if err != nil {
		return ios.DeviceEntry{}, fmt.Errorf("list USB devices: %w", err)
	}
	for _, entry := range entries.DeviceList {
		if entry.Properties.SerialNumber == dev.udid && entry.Properties.ConnectionType == "USB" {
			return entry, nil
		}
	}
	return ios.DeviceEntry{}, errors.New("iPhone is no longer available over USB")
}

func pixelCenter(pixel, size int) uint16 {
	return uint16((2*int64(pixel) + 1) * 65536 / (2 * int64(size)))
}

func withInputStream(ctx context.Context, entry ios.DeviceEntry, displayID int, action func(context.Context, ios.DeviceEntry) error) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	tunnel, err := openDeviceTunnel(ctx, entry)
	if err != nil {
		return fmt.Errorf("open USB CoreDevice tunnel: %w", err)
	}
	defer tunnel.Close()
	stop := context.AfterFunc(ctx, tunnel.Close)
	defer stop()
	entry, announcement, err := tunnel.entry(ctx, entry)
	if err != nil {
		return fmt.Errorf("discover CoreDevice services: %w", err)
	}
	defer announcement.Close()

	// iOS accepts but discards HID reports without an active media session.
	// Read only enough RTP to confirm startup; no video is decoded or saved.
	addr := tunnelAddress(tunnel.host, 0)
	receiver, err := gonet.DialUDP(tunnel.stack, &addr, nil, ipv6.ProtocolNumber)
	if err != nil {
		return fmt.Errorf("bind device media receiver: %w", err)
	}
	defer receiver.Close()
	service, err := display.New(entry)
	if err != nil {
		return fmt.Errorf("open device display service: %w", err)
	}
	defer service.Close()
	mediaID, err := service.StartVideoStream(ctx, display.VideoStreamRequest{
		ReceiverIP: tunnel.host.String(), ReceiverPort: receiver.LocalAddr().(*net.UDPAddr).Port,
		SenderIP: tunnel.phone.String(), DisplayID: displayID,
	})
	if mediaID != uuid.Nil {
		defer func() {
			cleanup, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			service.StopMediaStream(cleanup, mediaID)
		}()
	}
	if err != nil {
		return fmt.Errorf("start device display session: %w", err)
	}
	receiver.SetReadDeadline(time.Now().Add(3 * time.Second))
	packet := make([]byte, 65535)
	if _, err := receiver.Read(packet); err != nil {
		return fmt.Errorf("wait for the device display session: %w", err)
	}
	if err := wait(ctx, 250*time.Millisecond); err != nil {
		return err
	}
	return action(ctx, entry)
}

type touchPanel interface {
	TouchDown(hid.Point) error
	TouchUp(hid.Point) error
}

func performTouch(ctx context.Context, input touchPanel, from, to hid.Point, duration time.Duration, moving bool) error {
	if err := input.TouchDown(from); err != nil {
		return fmt.Errorf("send touch (outcome uncertain): %w", err)
	}
	if moving {
		start := time.Now()
		steps := max(1, int(duration/(16*time.Millisecond)))
		for i := 1; i <= steps; i++ {
			if err := wait(ctx, time.Until(start.Add(duration*time.Duration(i)/time.Duration(steps)))); err != nil {
				return fmt.Errorf("swipe outcome uncertain: %w", err)
			}
			x := int(from.X) + (int(to.X)-int(from.X))*i/steps
			y := int(from.Y) + (int(to.Y)-int(from.Y))*i/steps
			if err := input.TouchDown(hid.Point{X: uint16(x), Y: uint16(y)}); err != nil {
				return fmt.Errorf("move touch (outcome uncertain): %w", err)
			}
		}
	} else if err := wait(ctx, duration); err != nil {
		return fmt.Errorf("tap outcome uncertain: %w", err)
	}
	if err := input.TouchUp(to); err != nil {
		return fmt.Errorf("finish touch (outcome uncertain): %w", err)
	}
	return nil
}

func wait(ctx context.Context, duration time.Duration) error {
	timer := time.NewTimer(duration)
	defer timer.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-timer.C:
		return nil
	}
}
