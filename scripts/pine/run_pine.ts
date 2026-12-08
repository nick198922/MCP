// Runs tradedesk_signals.pine over saved candles with PineTS (a local Pine runtime) for check_parity.py; no network.
// deno run --allow-read --allow-env --allow-write=OUT run_pine.ts PINE DATA_DIR SYMBOL TF OUT
import { BaseProvider, PineTS } from "npm:pinets@0.13.1";

const [pine, dir, symbol, tf, out] = Deno.args;
const FILE: Record<string, string> = { "5": "5m", "240": "4h", "D": "1d", "1D": "1d" };
const MS: Record<string, number> = { "5m": 300_000, "4h": 14_400_000, "1d": 86_400_000 };

const name = (id: string) => id.split(":").pop()!.replace(".P", "");

class Files extends BaseProvider {
  constructor() {
    super({ requiresApiKey: false, providerName: "files" } as any);
  }
  getSupportedTimeframes() {
    return new Set(["5", "240", "D", "1D"]);
  }
  protected async _getMarketDataNative(id: string, timeframe: string, limit?: number, s?: number, e?: number) {
    return this.getMarketData(id, timeframe, limit, s, e);
  }
  async getMarketData(id: string, timeframe: string, _limit?: number, _s?: number, _e?: number) {
    const sym = name(id);
    const f = FILE[timeframe];
    const rows = JSON.parse(Deno.readTextFileSync(`${dir}/${sym}_${f}.json`));
    // the files hold closed bars only; TradingView also has the day still forming (the script never reads its prices)
    if (f === "1d" && FILE[tf] !== "1d") {
      const c = rows.at(-1)[4];
      rows.push([rows.at(-1)[0] + MS[f], c, c, c, c, 0]);
    }
    return rows.map((r: number[]) => ({
      openTime: r[0], open: r[1], high: r[2], low: r[3], close: r[4], volume: r[5], closeTime: r[0] + MS[f],
      quoteAssetVolume: 0, numberOfTrades: 0, takerBuyBaseAssetVolume: 0, takerBuyQuoteAssetVolume: 0, ignore: 0,
    })) as any;
  }
  async getSymbolInfo(id: string) {
    const sym = name(id);
    return {
      ticker: sym, tickerid: id, prefix: "X", root: sym, type: "crypto", basecurrency: sym.replace("USDT", ""), currency: "USDT",
      timezone: "Etc/UTC", session: "24x7", mintick: 0.00001, minmove: 1, pricescale: 100000, pointvalue: 1, description: sym,
      volumetype: "base", mincontract: 0.001,
    } as any;
  }
  configure() {}
}

const SETUPS = [["S3", 1], ["S3", -1], ["S12", 1], ["S12", -1], ["S14", 1], ["S14", -1], ["S16", 1], ["S16", -1], ["S17", 1],
  ["S17", -1], ["S28", 1], ["S38", -1], ["S39", -1], ["S40", 1]];
let src = Deno.readTextFileSync(pine) + `
t_get(string id, int sd, int f) =>
    float r = na
    if sigs.size() > 0
        for s in sigs
            if s.setup == id and s.side == sd
                r := f == 0 ? s.entry : f == 1 ? s.stop : f == 2 ? s.target : f_score(s, f_rr(s))
    r
`;
for (const [id, sd] of SETUPS) {
  for (let f = 0; f < 4; f++) src += `plot(t_get("${id}", ${sd}, ${f}), "${id}|${sd}|${f}")\n`;
}
src += `plot(poc, "poc")\nplot(nyEntry, "nyEntry")\nplot(nyStop, "nyStop")\nplot(nyTarget, "nyTarget")\n`;

const ctx: any = await new PineTS(new Files() as any, symbol, tf).run(src);
const res: Record<string, [number, number][]> = {};
for (const [k, p] of Object.entries(ctx.plots) as any) {
  if (!p?.data || !(k.includes("|") || ["poc", "nyEntry", "nyStop", "nyTarget"].includes(k))) continue;
  res[k] = p.data.filter((d: any) => d.value !== null && Number.isFinite(d.value)).map((d: any) => [d.time, d.value]);
}
Deno.writeTextFileSync(out, JSON.stringify(res));
console.log(symbol, tf, Object.entries(res).filter(([k]) => !k.includes("|") || k.endsWith("|0")).map(([k, v]) => `${k}:${v.length}`).join(" "));
