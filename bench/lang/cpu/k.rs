use std::time::Instant;
fn main() {
    let a: Vec<u64> = std::env::args().skip(1).map(|x| x.parse().unwrap()).collect();
    let (lo, hi) = (a[0].max(2), a[1]);
    let t0 = Instant::now();
    let mut small: Vec<u64> = Vec::new();
    let lim = (hi as f64).sqrt() as u64 + 2;
    for p in 2..lim { let mut ok = true; let mut q = 2; while q * q <= p { if p % q == 0 { ok = false; break; } q += 1; } if ok { small.push(p); } }
    let mut count = 0u64;
    for n in lo..hi { let mut prime = true; for &p in &small { if p * p > n { break; } if n % p == 0 { prime = false; break; } } if prime { count += 1; } }
    println!("{} {:.3}", count, t0.elapsed().as_secs_f64());
}
