package main
import ("fmt"; "math"; "os"; "strconv"; "time")
func main() {
	lo, _ := strconv.Atoi(os.Args[1]); hi, _ := strconv.Atoi(os.Args[2])
	t0 := time.Now()
	var small []int
	for p := 2; p < int(math.Sqrt(float64(hi)))+2; p++ { ok := true; for q := 2; q*q <= p; q++ { if p%q == 0 { ok = false; break } }; if ok { small = append(small, p) } }
	count := 0
	if lo < 2 { lo = 2 }
	for n := lo; n < hi; n++ { prime := true; for _, p := range small { if p*p > n { break }; if n%p == 0 { prime = false; break } }; if prime { count++ } }
	fmt.Printf("%d %.3f\n", count, time.Since(t0).Seconds())
}
