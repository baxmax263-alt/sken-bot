"""Value scanner za BetOle - Fix API credits, early exit, memory safe."""
import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
import math
import threading
import time
import gc
from http.server import BaseHTTPRequestHandler, HTTPServer

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(line_buffering=True)

import httpx
from rapidfuzz import fuzz
from dotenv import load_dotenv
from telegram.request import HTTPXRequest

load_dotenv()

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
MIN_EDGE = 0.02 
FUZZY_THRESHOLD = 60 

@dataclass
class BetoleMatch:
    home: str
    away: str
    league: str
    odds: dict 

@dataclass
class FairMatch:
    home: str
    away: str
    fair_probs: dict 

@dataclass
class ValueBet:
    match: str
    market: str
    betole_odd: float
    fair_odd: float
    edge: float 

def poisson_pmf(k, lam):
    if lam == 0: return 1.0 if k == 0 else 0.0
    return (lam**k * math.exp(-lam)) / math.factorial(k)

def poisson_cdf(k, lam):
    return sum(poisson_pmf(i, lam) for i in range(int(k) + 1))

def extract_odds(text: str) -> dict:
    odds = {}
    lines = [line.strip() for line in text.split('\n') if line.strip()]
    
    for i, line in enumerate(lines):
        if line == "KONAČAN ISHOD":
            try:
                if lines[i+1] == "1": odds["1"] = float(lines[i+2])
                if lines[i+3] == "X": odds["X"] = float(lines[i+4])
                if lines[i+5] == "2": odds["2"] = float(lines[i+6])
            except: pass
            
        if line == "UKUPNO GOLOVA":
            for j in range(i, min(i+40, len(lines)-1)):
                if lines[j] == "više 1.5": odds["over15"] = float(lines[j+1])
                elif lines[j] == "više 2.5": odds["over25"] = float(lines[j+1])
                elif lines[j] == "manje 3.5": odds["under35"] = float(lines[j+1])
                elif lines[j] == "manje 4.5": odds["under45"] = float(lines[j+1])
                
        if line == "OBA TIMA DAJU GOL":
            try:
                if lines[i+1] == "gg": odds["btts"] = float(lines[i+2])
            except: pass
            
        if line == "WINNER": 
            try:
                if lines[i+1] == "win 1": odds["dnb1"] = float(lines[i+2])
                if lines[i+3] == "win 2": odds["dnb2"] = float(lines[i+4])
            except: pass
            
        if line == "ŠANSA": 
            try:
                if lines[i+1] == "ki 1 v Ip 1": odds["at1"] = float(lines[i+2])
                if lines[i+5] == "ki 2 v Ip 2": odds["at2"] = float(lines[i+6])
            except: pass
            
    return odds

def match_names(a_home, a_away, b_home, b_away) -> bool:
    h = fuzz.token_set_ratio(a_home.lower(), b_home.lower())
    aw = fuzz.token_set_ratio(a_away.lower(), b_away.lower())
    return h >= FUZZY_THRESHOLD and aw >= FUZZY_THRESHOLD

async def route_intercept(route):
    if route.request.resource_type in ["image", "media", "stylesheet", "font", "other"]:
        await route.abort()
    else:
        await route.continue_()

async def scrape_betole(fair_matches: list[FairMatch], league_filter: str) -> list[BetoleMatch]:
    from playwright.async_api import async_playwright
    matches: list[BetoleMatch] = []
    
    # RANA PROVERA: ako nema fer meceva, ne pokreci pretrazivac
    if len(fair_matches) == 0:
        print("Nema fer meceva na API-ju. Prekidam pre pokretanja pretrazivaca.")
        return []
    
    browser = None
    page = None
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=True, 
                args=[
                    "--no-sandbox", 
                    "--disable-setuid-sandbox", 
                    "--disable-dev-shm-usage", 
                    "--disable-gpu",
                    "--single-process",
                    "--no-zygote",
                    "--js-flags=--max-old-space-size=128"
                ]
            )
            page = await browser.new_page()
            await page.set_viewport_size({"width": 400, "height": 800})
            page.set_default_timeout(60000) 
            await page.route("**/*", route_intercept)
            
            print(f"Otvaram BetOle (Filter: {league_filter})...")
            await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
            
            await page.wait_for_selector("ds-promo-match-prematch", state="attached")
            await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
            await page.wait_for_timeout(1500)
            
            print("Skrolujem (3 puta)...")
            for _ in range(3):
                await page.mouse.wheel(0, 2000)
                await page.wait_for_timeout(800)
                await page.evaluate("document.querySelector('ion-content').scrollToBottom(0, 1000);")
                await page.wait_for_timeout(800)
            
            mecevi = page.locator("ds-promo-match-prematch")
            count = await mecevi.count()
            print(f"Pronasao sam {count} meceva. Filtriram i skeniram do 8.")
            
            processed = 0
            for i in range(min(count, 15)): 
                if processed >= 8: 
                    break
                    
                try:
                    current_match = mecevi.nth(i)
                    
                    if league_filter:
                        league_el = await current_match.locator(".es-match-league").all_inner_texts()
                        if not league_el: continue
                        league_name = league_el[0].strip()
                        if fuzz.token_set_ratio(league_filter.lower(), league_name.lower()) < 75:
                            continue
                    else:
                        league_el = await current_match.locator(".es-match-league").all_inner_texts()
                        league_name = league_el[0].strip() if league_el else "Unknown"
                        
                    teams = await current_match.locator(".es-match-teams-item").all_inner_texts()
                    if len(teams) < 2: continue
                    
                    home = teams[0].strip()
                    away = teams[1].strip()
                    
                    print(f"Proveravam ({league_name}): {home} vs {away}")
                    
                    fm = next((f for f in fair_matches if match_names(home, away, f.home, f.away)), None)
                    
                    if fm:
                        print(f"--> POKLOPLJENO: {fm.home} vs {fm.away}")
                        await current_match.click(force=True)
                        await page.wait_for_timeout(4000) 
                        
                        text = await page.inner_text("body")
                        odds = extract_odds(text)
                        
                        if odds:
                            matches.append(BetoleMatch(home, away, league_name, odds))
                            print(f"    Uzete kvote: {list(odds.keys())}")
                            processed += 1
                        
                        await page.go_back()
                        await page.wait_for_selector("ds-promo-match-prematch", state="attached", timeout=30000)
                        await page.wait_for_timeout(1200)
                        await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                        
                        gc.collect() 
                        mecevi = page.locator("ds-promo-match-prematch")
                except Exception as inner_e:
                    print(f"Preskacem mec zbog greske: {inner_e}")
                    try:
                        await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded", timeout=45000)
                        await page.wait_for_selector("ds-promo-match-prematch", state="attached", timeout=30000)
                        await page.wait_for_timeout(1500)
                        await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                        mecevi = page.locator("ds-promo-match-prematch")
                    except: pass
                    continue
    except Exception as ex:
        print(f"Kriticna greska: {ex}")
    finally:
        try:
            if page: await page.close()
        except: pass
        try:
            if browser: await browser.close()
        except: pass
        gc.collect()
            
    return matches

def calculate_all_markets_probs(p_1, p_x, p_2, p_over25=None):
    total_goals = 2.6
    valid_over25 = False
    
    # SANITY CHECK: samo ako je 0.05 < p_over25 < 0.62 (fer kvota 1.61 - 20.0)
    # Odbija pogresnu liniju 2.0 (kvota ~1.51)
    if p_over25 is not None and 0.05 < p_over25 < 0.62:
        total_goals = -math.log(1 - p_over25) / 0.2 if p_over25 < 0.5 else 2.5 + (p_over25 - 0.5) * 2
        valid_over25 = True
    
    home_strength = p_1 / (p_1 + p_2) if (p_1 + p_2) > 0 else 0.5
    lambda_home = total_goals * home_strength
    lambda_away = total_goals * (1 - home_strength)

    probs = {}
    probs["1"] = p_1
    probs["X"] = p_x
    probs["2"] = p_2
    probs["over15"] = 1 - poisson_cdf(1, total_goals)
    probs["under35"] = poisson_cdf(3, total_goals)
    probs["under45"] = poisson_cdf(4, total_goals)
    probs["home_over15"] = 1 - poisson_cdf(1, lambda_home)
    probs["away_over15"] = 1 - poisson_cdf(1, lambda_away)
    
    p_home_0 = poisson_pmf(0, lambda_home)
    p_away_0 = poisson_pmf(0, lambda_away)
    probs["btts"] = 1 - p_home_0 - p_away_0 + (p_home_0 * p_away_0)
    
    if (p_1 + p_2) > 0:
        probs["dnb1"] = p_1 / (p_1 + p_2)
        probs["dnb2"] = p_2 / (p_1 + p_2)
        
    at1 = p_1 + p_x * (0.503 * p_1 - 0.180) + p_2 * (0.525 * p_1 + 0.058)
    at2 = p_2 + p_x * (0.503 * p_2 - 0.180) + p_1 * (0.525 * p_2 + 0.058)
    
    probs["at1"] = max(p_1, min(0.99, at1))
    probs["at2"] = max(p_2, min(0.99, at2))

    if valid_over25:
        probs["over25"] = 1 - poisson_cdf(2, total_goals)

    return probs

async def fetch_fair_odds(league_filter: str) -> list[FairMatch]:
    # Mapa: filter -> samo potrebna liga (stedi API kredite)
    league_map = {
        "Premier League": ["soccer_epl"],
        "LaLiga": ["soccer_spain_la_liga"],
        "Bundesliga": ["soccer_germany_bundesliga"],
        "Serie A": ["soccer_italy_serie_a"],
        "Ligue 1": ["soccer_france_ligue_one"],
        "Champions League": ["soccer_uefa_champs_league"],
        "Eredivisie": ["soccer_netherlands_eredivisie"],
        "Primeira Liga": ["soccer_portugal_primeira_liga"],
        "Super Liga": ["soccer_serbia_superliga"]
    }
    
    all_keys = [
        "soccer_uefa_champs_league",
        "soccer_uefa_europa_league",
        "soccer_uefa_europa_conference_league",
        "soccer_epl",                 
        "soccer_spain_la_liga",       
        "soccer_italy_serie_a",       
        "soccer_germany_bundesliga",  
        "soccer_france_ligue_one",    
        "soccer_efl_champ",
        "soccer_netherlands_eredivisie",
        "soccer_portugal_primeira_liga"
    ]
    
    if league_filter:
        keys_to_fetch = league_map.get(league_filter, [])
    else:
        keys_to_fetch = all_keys
    
    out: list[FairMatch] = []
    
    async with httpx.AsyncClient(timeout=20) as c:
        for key in keys_to_fetch:
            url = f"https://api.the-odds-api.com/v4/sports/{key}/odds"
            params = {
                "apiKey": ODDS_API_KEY,
                "regions": "eu",
                "markets": "h2h,totals",
                "bookmakers": "pinnacle",
                "oddsFormat": "decimal",
            }
            try:
                r = await c.get(url, params=params)
                if r.status_code != 200:
                    print(f"API GRESKA za {key}: HTTP {r.status_code} - {r.text[:200]}")
                    continue
                data = r.json()
            except Exception as e:
                print(f"API mreza greska za {key}: {e}")
                continue

            for game in data:
                try:
                    pinny = next(b for b in game["bookmakers"] if b["key"] == "pinnacle")
                except StopIteration:
                    continue
                
                p_1 = p_x = p_2 = 0
                p_over25 = None
                
                for mkt in pinny["markets"]:
                    if mkt["key"] == "h2h":
                        raw = {o["name"]: 1 / o["price"] for o in mkt["outcomes"]}
                        total = sum(raw.values())
                        p_1 = raw.get(game["home_team"], 0) / total
                        p_2 = raw.get(game["away_team"], 0) / total
                        p_x = raw.get("Draw", 0) / total
                    elif mkt["key"] == "totals":
                        for line in mkt["outcomes"]:
                            if abs(line.get("point", 0) - 2.5) < 0.01:
                                if line["name"] == "Over":
                                    p_over25_temp = 1 / line["price"]
                                    under = next((o for o in mkt["outcomes"] if o["name"] == "Under" and abs(o.get("point", 0) - 2.5) < 0.01), None)
                                    if under:
                                        p_under = 1 / under["price"]
                                        p_over25 = p_over25_temp / (p_over25_temp + p_under)

                if p_1 > 0 and p_2 > 0:
                    all_probs = calculate_all_markets_probs(p_1, p_x, p_2, p_over25)
                    out.append(FairMatch(game["home_team"], game["away_team"], all_probs))
    return out

async def find_value(betole: list[BetoleMatch], fair: list[FairMatch]) -> list[ValueBet]:
    results: list[ValueBet] = []
    for bm in betole:
        fm = next((f for f in fair if match_names(bm.home, bm.away, f.home, f.away)), None)
        if not fm: continue
        
        for market, betole_odd in bm.odds.items():
            if market in ["under35", "under45"]:
                continue 
                
            if market not in fm.fair_probs: continue
            fair_prob = fm.fair_probs[market]
            fair_odd = 1 / fair_prob
            edge = (fair_prob * betole_odd) - 1
            
            if edge >= MIN_EDGE:
                results.append(ValueBet(
                    match=f"{bm.home} vs {bm.away} ({bm.league})",
                    market=market.upper(),
                    betole_odd=betole_odd,
                    fair_odd=round(fair_odd, 2),
                    edge=round(edge * 100, 2),
                ))
    return sorted(results, key=lambda v: v.edge, reverse=True)

async def scan(league_filter: str) -> list[ValueBet]:
    print(f"1. Preuzimam fer kvote sa API-ja (Filter: {league_filter})...")
    fair = await fetch_fair_odds(league_filter)
    print(f"   Uspesno ucitano {len(fair)} fer meceva.")
    
    print(f"2. Skeniram BetOle (do 8 meceva) za ligu: {league_filter}...")
    betole = await scrape_betole(fair, league_filter)
    
    return await find_value(betole, fair)

def format_results(values: list[ValueBet], league_filter: str) -> str:
    if not values:
        return f"Skeniranje za '{league_filter}' zavrseno. Nema value betova iznad 2% edge-a."
    lines = [f"Pronađeno {len(values)} value betova za '{league_filter}':\n"]
    for v in values:
        lines.append(f"🟢 {v.match}\n   {v.market} @ {v.betole_odd:.2f} (fer: {v.fair_odd:.2f}) -> +{v.edge}%\n")
    return "\n".join(lines)

def run_bot():
    from telegram import Update
    from telegram.ext import Application, CommandHandler, ContextTypes

    async def run_scan_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE, filter_ime: str):
        title = filter_ime if filter_ime else "sve lige"
        await update.message.reply_text(f"⏳ Skeniram BetOle za: {title} (do 8 mečeva)... Molim sačekajte.")
        try:
            values = await scan(filter_ime)
            await update.message.reply_text(format_results(values, title))
        except Exception as e:
            await update.message.reply_text(f"❌ Greška: {e}")
            
        await update.message.reply_text("♻️ Skeniranje zavrseno. Restartujem server da oslobodim memoriju...")
        time.sleep(2)
        os._exit(0) 

    async def cmd_restart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("🔄 Primoran sam da se restartujem. Sacekajte 40 sekundi, pa posaljite /sken ponovo.")
        time.sleep(1)
        os._exit(0)

    async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "Dobrodošao! Koristi komande:\n"
            "/sken - Skenira do 8 mečeva (sve lige)\n"
            "/england - Premier League\n"
            "/spain - LaLiga\n"
            "/germany - Bundesliga\n"
            "/italy - Serie A\n"
            "/france - Ligue 1\n"
            "/champions - Liga Šampiona\n"
            "/netherlands - Holandija Eredivisie\n"
            "/portugal - Portugal Primeira Liga\n"
            "/serbia - Super Liga\n"
            "/restart - Resetuje server ako zapne"
        )

    async def cmd_sken(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "")

    async def cmd_england(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Premier League")
        
    async def cmd_spain(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "LaLiga")
        
    async def cmd_germany(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Bundesliga")
        
    async def cmd_italy(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Serie A")
        
    async def cmd_france(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Ligue 1")
        
    async def cmd_serbia(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Super Liga")

    async def cmd_champions(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Champions League")
        
    async def cmd_netherlands(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Eredivisie")
        
    async def cmd_portugal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await run_scan_command(update, ctx, "Primeira Liga")

    request = HTTPXRequest(connect_timeout=600, read_timeout=600, write_timeout=600)
    
    print("Cekam 5 sekundi da se stari proces ugasi...")
    time.sleep(5)
    
    app = Application.builder().token(TELEGRAM_TOKEN).request(request).build()
    
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("sken", cmd_sken))
    app.add_handler(CommandHandler("england", cmd_england))
    app.add_handler(CommandHandler("spain", cmd_spain))
    app.add_handler(CommandHandler("germany", cmd_germany))
    app.add_handler(CommandHandler("italy", cmd_italy))
    app.add_handler(CommandHandler("france", cmd_france))
    app.add_handler(CommandHandler("serbia", cmd_serbia))
    app.add_handler(CommandHandler("champions", cmd_champions))
    app.add_handler(CommandHandler("netherlands", cmd_netherlands))
    app.add_handler(CommandHandler("portugal", cmd_portugal))
    app.add_handler(CommandHandler("restart", cmd_restart))
    
    print("Bot pokrenut. Sve komande su spremne.")
    app.run_polling(drop_pending_updates=True)

class DummyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

def run_dummy_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), DummyHandler)
    print(f"Web server running on port {port}")
    server.serve_forever()

if __name__ == "__main__":
    threading.Thread(target=run_dummy_server, daemon=True).start()
    run_bot()
