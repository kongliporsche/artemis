package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/danielpaulus/go-ios/ios/springboard"
)

type installedApp struct {
	Name     string `json:"name"`
	BundleID string `json:"bundleIdentifier"`
}

func resolveApp(ctx context.Context, run runDeviceCommand, dev device, input string, readNames func(context.Context, device) (map[string]string, error)) (string, error) {
	input = strings.TrimSpace(input)
	if bundleID.MatchString(input) {
		return input, nil
	}
	raw, err := run(ctx, "device", "info", "apps", "--device", dev.ID,
		"--include-all-apps", "--json-output", "-", "--quiet", "--timeout", "15")
	if err != nil {
		return "", fmt.Errorf("list installed iPhone apps: %w", err)
	}
	var response struct {
		Info   struct{ Outcome string }
		Result *struct{ Apps *[]installedApp }
	}
	if err := json.Unmarshal(raw, &response); err != nil {
		return "", fmt.Errorf("decode installed iPhone apps: %w", err)
	}
	if response.Info.Outcome != "success" || response.Result == nil || response.Result.Apps == nil {
		return "", errors.New("could not list installed iPhone apps")
	}
	apps := *response.Result.Apps
	names, err := readNames(ctx, dev)
	if err != nil {
		return "", fmt.Errorf("cannot safely resolve app %q without localized home screen names: %w", input, err)
	}
	id, err := matchAppName(input, apps, names)
	if err != nil {
		return "", err
	}
	if id == "" {
		return "", fmt.Errorf("no installed app named %q; use its bundle ID", input)
	}
	return id, nil
}

func matchAppName(name string, apps []installedApp, aliases map[string]string) (string, error) {
	matches := make(map[string]bool)
	for _, app := range apps {
		if !bundleID.MatchString(app.BundleID) {
			continue
		}
		if strings.EqualFold(strings.TrimSpace(app.Name), name) ||
			strings.EqualFold(strings.TrimSpace(aliases[app.BundleID]), name) {
			matches[app.BundleID] = true
		}
	}
	if len(matches) > 1 {
		return "", fmt.Errorf("multiple installed apps are named %q; use the bundle ID", name)
	}
	for id := range matches {
		return id, nil
	}
	return "", nil
}

func homeScreenNames(ctx context.Context, dev device) (map[string]string, error) {
	entry, err := findUSBDevice(dev)
	if err != nil {
		return nil, err
	}
	client, err := springboard.NewClient(entry)
	if err != nil {
		return nil, err
	}
	defer client.Close()
	readCtx, cancel := context.WithTimeout(ctx, 3*time.Second)
	defer cancel()
	stop := context.AfterFunc(readCtx, func() { client.Close() })
	defer stop()
	layout, err := client.GetIconLayout("2")
	if err != nil {
		return nil, fmt.Errorf("read iPhone home screen: %w", err)
	}
	names := make(map[string]string)
	collectAppNames(layout, names, 0)
	return names, nil
}

func collectAppNames(value any, names map[string]string, depth int) {
	if depth > 12 {
		return
	}
	switch value := value.(type) {
	case []any:
		for _, item := range value {
			collectAppNames(item, names, depth+1)
		}
	case map[string]any:
		id, _ := value["bundleIdentifier"].(string)
		name, _ := value["displayName"].(string)
		if id != "" && strings.TrimSpace(name) != "" {
			names[id] = name
		}
		for _, item := range value {
			collectAppNames(item, names, depth+1)
		}
	}
}
