// Minimal in-memory dispatch server (same wire protocol), Go stdlib.
package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"os"
	"strconv"
	"sync"
)

type task struct {
	ID      string          `json:"id"`
	Kind    string          `json:"kind"`
	Payload json.RawMessage `json:"payload"`
}

var (
	mu    sync.Mutex
	q     []task
	head  int
	n     int
	done  int
	token []byte
)

func main() {
	token = []byte(os.Args[2])
	http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		m := hmac.New(sha256.New, token)
		m.Write([]byte(r.Header.Get("X-DH-Ts") + "." + r.URL.Path + "."))
		m.Write(body)
		if !hmac.Equal([]byte(hex.EncodeToString(m.Sum(nil))), []byte(r.Header.Get("X-DH-Sig"))) {
			w.WriteHeader(401)
			w.Write([]byte(`{"error":"unauthorized"}`))
			return
		}
		var out any = map[string]any{}
		switch r.URL.Path {
		case "/submit":
			var b struct{ Tasks []task }
			json.Unmarshal(body, &b)
			mu.Lock()
			for _, t := range b.Tasks {
				n++
				t.ID = "j." + strconv.Itoa(n)
				q = append(q, t)
			}
			mu.Unlock()
		case "/lease":
			var b map[string]any
			json.Unmarshal(body, &b)
			ts := []task{}
			mu.Lock()
			if head < len(q) {
				ts = append(ts, q[head])
				head++
			}
			mu.Unlock()
			out = map[string]any{"tasks": ts}
		case "/complete":
			var b map[string]any
			json.Unmarshal(body, &b)
			mu.Lock()
			done++
			mu.Unlock()
			out = map[string]any{"accepted": true}
		default:
			var b map[string]any
			json.Unmarshal(body, &b)
		}
		data, _ := json.Marshal(out)
		w.Header().Set("Content-Type", "application/json")
		w.Write(data)
	})
	http.ListenAndServe("127.0.0.1:"+os.Args[1], nil)
}
