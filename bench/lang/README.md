# Language comparison

Build and run (needs go, cargo, node/bun, gcc, javac):

    go build -o loadgen loadgen.go
    (cd goserver && go build -o ../server_go main.go)
    (cd rsserver && cargo build --release && cp target/release/rsserver ../server_rs)
    ./server_go 8814 bench &          # or: python3 server.py / node server.js / bun server.js / ./server_rs
    ./loadgen http://127.0.0.1:8814 bench 40000 32

`loadgen` speaks the real DroidHive protocol, so it can also be pointed at
`python -m droidhive coordinator`. Read server CPU time from /proc/<pid>/stat:
on a small machine the load generator is the bottleneck, not the server.

CPU kernel: `cpu/k.{py,js,go,rs,c}` and `cpu/K.java`, each `<lo> <hi>`.
