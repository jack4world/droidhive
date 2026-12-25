// Load generator speaking the DroidHive wire protocol (HMAC-signed JSON over HTTP).
// usage: loadgen URL TOKEN TASKS CONCURRENCY
package main

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"sort"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

var url, token string
var client = &http.Client{Transport: &http.Transport{MaxIdleConnsPerHost: 256, Proxy: nil}, Timeout: 60 * time.Second}

func post(path string, v any, out any) (time.Duration, error) {
	body, _ := json.Marshal(v)
	ts := strconv.FormatInt(time.Now().Unix(), 10)
	m := hmac.New(sha256.New, []byte(token))
	m.Write([]byte(ts + "." + path + "."))
	m.Write(body)
	req, _ := http.NewRequest("POST", url+path, bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-DH-Ts", ts)
	req.Header.Set("X-DH-Sig", hex.EncodeToString(m.Sum(nil)))
	t0 := time.Now()
	resp, err := client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(resp.Body)
	d := time.Since(t0)
	if resp.StatusCode != 200 {
		return d, fmt.Errorf("http %d %s", resp.StatusCode, b)
	}
	if out != nil {
		return d, json.Unmarshal(b, out)
	}
	return d, nil
}

type M = map[string]any

func pct(d []time.Duration, p float64) float64 {
	if len(d) == 0 {
		return 0
	}
	return float64(d[int(float64(len(d)-1)*p)].Microseconds()) / 1000
}

func main() {
	url, token = os.Args[1], os.Args[2]
	n, _ := strconv.Atoi(os.Args[3])
	conc, _ := strconv.Atoi(os.Args[4])
	for sent := 0; sent < n; sent += 2000 {
		k := 2000
		if n-sent < k {
			k = n - sent
		}
		tasks := make([]M, k)
		for i := range tasks {
			tasks[i] = M{"key": "t" + strconv.Itoa(i), "kind": "echo", "payload": M{"value": i, "prompt": "summarise document number " + strconv.Itoa(i)}}
		}
		if _, err := post("/submit", M{"name": "load", "tasks": tasks}, nil); err != nil {
			fmt.Println("submit:", err)
			os.Exit(1)
		}
	}
	var done int64
	var mu sync.Mutex
	var lease, comp []time.Duration
	var wg sync.WaitGroup
	start := time.Now()
	for w := 0; w < conc; w++ {
		wg.Add(1)
		go func(w int) {
			defer wg.Done()
			id := "lg" + strconv.Itoa(w)
			post("/register", M{"worker_id": id, "info": M{"name": id, "kinds": []string{"echo"}, "cores": 8, "ram_mb": 4000, "perf": 1}}, nil)
			var l, c []time.Duration
			empty := 0
			for atomic.LoadInt64(&done) < int64(n) && empty < 50 {
				var r struct {
					Tasks []struct {
						ID string `json:"id"`
					} `json:"tasks"`
				}
				d, err := post("/lease", M{"worker_id": id, "health": M{"battery": 80, "temp": 31.5}, "free": 1, "wait": 0}, &r)
				if err != nil {
					fmt.Println("lease:", err)
					return
				}
				if len(r.Tasks) == 0 {
					empty++
					time.Sleep(2 * time.Millisecond)
					continue
				}
				l = append(l, d)
				for _, t := range r.Tasks {
					d, err := post("/complete", M{"worker_id": id, "task_id": t.ID, "status": "ok", "runtime": 0.001,
						"result": M{"answer": "42", "steps": 3, "tokens_in": 812, "tokens_out": 96}}, nil)
					if err != nil {
						fmt.Println("complete:", err)
						return
					}
					c = append(c, d)
					atomic.AddInt64(&done, 1)
				}
			}
			mu.Lock()
			lease = append(lease, l...)
			comp = append(comp, c...)
			mu.Unlock()
		}(w)
	}
	wg.Wait()
	el := time.Since(start).Seconds()
	sort.Slice(lease, func(i, j int) bool { return lease[i] < lease[j] })
	sort.Slice(comp, func(i, j int) bool { return comp[i] < comp[j] })
	fmt.Printf("{\"done\":%d,\"seconds\":%.2f,\"tasks_per_s\":%.0f,\"lease_p50_ms\":%.2f,\"lease_p99_ms\":%.2f,\"complete_p50_ms\":%.2f,\"complete_p99_ms\":%.2f}\n",
		done, el, float64(done)/el, pct(lease, .5), pct(lease, .99), pct(comp, .5), pct(comp, .99))
}
