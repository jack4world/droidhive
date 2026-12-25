import sys, time
lo, hi = int(sys.argv[1]), int(sys.argv[2])
t0 = time.perf_counter()
small = [p for p in range(2, int(hi ** 0.5) + 2) if all(p % q for q in range(2, int(p ** 0.5) + 1))]
count = 0
for n in range(max(lo, 2), hi):
    for p in small:
        if p * p > n:
            count += 1
            break
        if n % p == 0:
            break
    else:
        count += 1
print(count, round(time.perf_counter() - t0, 3))
