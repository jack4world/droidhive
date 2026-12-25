#include <stdio.h>
#include <stdlib.h>
#include <math.h>
#include <time.h>
int main(int c, char **v) {
    long lo = atol(v[1]), hi = atol(v[2]); struct timespec a, b; clock_gettime(CLOCK_MONOTONIC, &a);
    long lim = (long)sqrt((double)hi) + 2, ns = 0, *small = malloc(sizeof(long) * lim);
    for (long p = 2; p < lim; p++) { int ok = 1; for (long q = 2; q * q <= p; q++) if (p % q == 0) { ok = 0; break; } if (ok) small[ns++] = p; }
    long count = 0; if (lo < 2) lo = 2;
    for (long n = lo; n < hi; n++) { int prime = 1; for (long i = 0; i < ns; i++) { long p = small[i]; if (p * p > n) break; if (n % p == 0) { prime = 0; break; } } count += prime; }
    clock_gettime(CLOCK_MONOTONIC, &b);
    printf("%ld %.3f\n", count, (b.tv_sec - a.tv_sec) + (b.tv_nsec - a.tv_nsec) / 1e9); return 0;
}
