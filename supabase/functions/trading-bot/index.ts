Deno.serve(async () => {
  try {
    const response = await fetch("https://api.binance.com/api/v3/klines?symbol=BTCUSDT&interval=5m&limit=50", {signal: AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error("Market data unavailable: " + response.status);
    const candles = await response.json();
    if (!Array.isArray(candles) || candles.length < 26) throw new Error("Insufficient data");
    const prices = candles.map((c: unknown[]) => Number(c[4]));
    if (!prices.every(Number.isFinite)) throw new Error("Invalid data");
    const closed = prices.slice(0,-1);
    const sma = (n: number) => closed.slice(-n).reduce((a,b)=>a+b,0)/n;
    return Response.json({mode:"READ_ONLY",symbol:"BTCUSDT",price:prices.at(-1),ma7:sma(7),ma25:sma(25),timestamp:new Date().toISOString()});
  } catch (error) {
    return Response.json({success:false,error:String(error)}, {status:502});
  }
});
