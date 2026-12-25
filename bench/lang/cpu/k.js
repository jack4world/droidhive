const lo = +process.argv[2], hi = +process.argv[3];
const t0 = performance.now();
const small = [];
for (let p = 2; p < Math.floor(Math.sqrt(hi)) + 2; p++) { let ok = true; for (let q = 2; q * q <= p; q++) if (p % q === 0) { ok = false; break; } if (ok) small.push(p); }
let count = 0;
for (let n = Math.max(lo, 2); n < hi; n++) { let prime = true; for (const p of small) { if (p * p > n) break; if (n % p === 0) { prime = false; break; } } if (prime) count++; }
console.log(count, ((performance.now() - t0) / 1000).toFixed(3));
