// Copyright (c) 2026 Beijing Volcano Engine Technology Co., Ltd.
// SPDX-License-Identifier: Apache-2.0

package openviking

import (
	"context"
	"net/http"
	"reflect"
	"testing"
)

func TestGrepMatchingFiles(t *testing.T) {
	limit := 2
	for _, tc := range []struct {
		name string
		opts *GrepOptions
	}{
		{"omitted", nil},
		{"false", &GrepOptions{}},
		{"true", &GrepOptions{FilesWithMatches: true, NodeLimit: &limit, Tags: []string{"team=search"}, ExcludeURI: "resources/private"}},
	} {
		for _, multi := range []bool{false, true} {
			t.Run(tc.name+map[bool]string{false: "/single", true: "/multi"}[multi], func(t *testing.T) {
				want := map[string]any{"matches": []any{map[string]any{"uri": "viking://resources/a.md", "size": float64(128)}}}
				if tc.opts != nil && tc.opts.FilesWithMatches {
					want = map[string]any{"files": []any{"viking://resources/a.md"}, "count": float64(1), "files_scanned": float64(3), "limit_reached": true, "notice": "index-based candidate retrieval"}
				}
				client, closeServer := testClient(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method+" "+r.URL.Path != "POST /api/v1/search/grep" {
						t.Fatalf("request = %s %s", r.Method, r.URL)
					}
					body := readJSONBody(t, r)
					var scope any = "viking://resources"
					if multi {
						scope = []any{"viking://resources", "viking://resources/sub"}
					}
					if !reflect.DeepEqual(body["uri"], scope) || body["pattern"] != "needle" {
						t.Fatalf("search scope/body = %#v", body)
					}
					if tc.opts != nil && tc.opts.FilesWithMatches {
						if body["files_with_matches"] != true || body["node_limit"] != float64(2) || body["exclude_uri"] != "viking://resources/private" || !reflect.DeepEqual(body["tags"], []any{"team=search"}) {
							t.Fatalf("file-mode request = %#v", body)
						}
					} else {
						requireBodyKeysAbsent(t, body, "files_with_matches")
					}
					writeOK(t, w, want)
				}))
				defer closeServer()
				var result map[string]any
				var err error
				if multi {
					result, err = client.GrepMulti(context.Background(), []string{"resources", "resources/sub"}, "needle", tc.opts)
				} else {
					result, err = client.Grep(context.Background(), "resources", "needle", tc.opts)
				}
				if err != nil || !reflect.DeepEqual(result, want) {
					t.Fatalf("result = %#v, error = %v; want %#v", result, err, want)
				}
			})
		}
	}
}
