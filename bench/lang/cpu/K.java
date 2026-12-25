public class K { public static void main(String[] v) {
    long lo = Math.max(2, Long.parseLong(v[0])), hi = Long.parseLong(v[1]); long t0 = System.nanoTime();
    int lim = (int) Math.sqrt((double) hi) + 2; long[] small = new long[lim]; int ns = 0;
    for (long p = 2; p < lim; p++) { boolean ok = true; for (long q = 2; q * q <= p; q++) if (p % q == 0) { ok = false; break; } if (ok) small[ns++] = p; }
    long count = 0;
    for (long n = lo; n < hi; n++) { boolean prime = true; for (int i = 0; i < ns; i++) { long p = small[i]; if (p * p > n) break; if (n % p == 0) { prime = false; break; } } if (prime) count++; }
    System.out.printf("%d %.3f%n", count, (System.nanoTime() - t0) / 1e9); } }
