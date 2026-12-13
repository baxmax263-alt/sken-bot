"""Value scanner za BetOle - Multi-League sa ispravkama za spor server."""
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
    
    async with async_playwright() as p:
        try:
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
            page.set_default_timeout(30000) # Smanjen timeout da ne visi previse
            await page.route("**/*", route_intercept)
            
            print(f"Otvaram BetOle (Tražim ligu: {league_filter})...")
            await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
            
            await page.wait_for_selector("ds-promo-match-prematch", state="attached")
            await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
            await page.wait_for_timeout(2000)
            
            print("Skrolujem da ucitam vise meceva...")
            for _ in range(4):
                await page.mouse.wheel(0, 2000)
                await page.wait_for_timeout(1000)
                await page.evaluate("document.querySelector('ion-content').scrollToBottom(0, 1000);")
                await page.wait_for_timeout(1000)
            
            mecevi = page.locator("ds-promo-match-prematch")
            count = await mecevi.count()
            print(f"Pronasao sam {count} meceva ukupno. Filtriram za: {league_filter}...")
            
            processed = 0
            for i in range(min(count, 30)):
                if processed >= 5:
                    break 
                    
                try:
                    current_match = mecevi.nth(i)
                    
                    league_el = await current_match.locator(".es-match-league").all_inner_texts()
                    if not league_el: continue
                    league_name = league_el[0].strip()
                    
                    # FUZZY FILTER ZA LIGU (npr. "Spain: LaLiga" ce prepoznati "LaLiga")
                    if fuzz.token_set_ratio(league_filter.lower(), league_name.lower()) < 75:
                        continue
                        
                    teams = await current_match.locator(".es-match-teams-item").all_inner_texts()
                    if len(teams) < 2: continue
                    
                    home = teams[0].strip()
                    away = teams[1].strip()
                    
                    print(f"Proveravam ({league_name}): {home} vs {away}")
                    
                    fm = next((f for f in fair_matches if match_names(home, away, f.home, f.away)), None)
                    
                    if fm:
                        print(f"--> POKLOPLJENO: {fm.home} vs {fm.away}")
                        await current_match.click(force=True)
                        
                        # PAMETNO CEKANJE: Cekamo da se pojavi tekst kvota (do 10s)
                        try:
                            await page.wait_for_selector("text=KONAČAN ISHOD", timeout=10000)
                        except:
                            print("    Ucitavanje kvota je predugo trajalo, pokusavam da uzmem sta ima.")
                        
                        await page.wait_for_timeout(1000) # Kratka pauza za sigurnost
                        
                        text = await page.inner_text("body")
                        odds = extract_odds(text)
                        
                        if odds:
                            matches.append(BetoleMatch(home, away, league_name, odds))
                            print(f"    Uzete kvote: {list(odds.keys())}")
                            processed += 1
                        else:
                            print("    Nema kvota u tekstu, preskacem.")
                        
                        # SIGURNO VRACANJE NAZAD
                        try:
                            await page.go_back(wait_until="domcontentloaded")
                            await page.wait_for_selector("ds-promo-match-prematch", state="attached", timeout=15000)
                        except:
                            print("    go_back nije uspeo, ucitavam pocetnu ispocetka.")
                            await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
                            await page.wait_for_selector("ds-promo-match-prematch", state="attached")
                            
                        await page.wait_for_timeout(1500)
                        await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                        
                        mecevi = page.locator("ds-promo-match-prematch")
                except Exception as inner_e:
                    print(f"Preskacem mec zbog greske: {inner_e}")
                    try:
                        await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
                        await page.wait_for_selector("ds-promo-match-prematch", state="attached")
                        await page.wait_for_timeout(1500)
                        await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                        mecevi = page.locator("ds-promo-match-prematch")
                    except: pass
                    continue
            
            await browser.close()
        except Exception as ex:
            print(f"Kriticna greska: {ex}")
            return []
            
    return matches

def calculate_all_markets_probs(p_1, p_x, p_2, p_over25=None):
    total_goals = 2.6
    if p_over25 is not None and p_over25 > 0.05 and p_over25 < 0.95:
        total_goals = -math.log(1 - p_over25) / 0.2 if p_over25 < 0.5 else 2.5 + (p_over25 - 0.5) * 2
    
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

    if p_over25 is not None:
        probs["over25"] = 1 - poisson_cdf(2, total_goals)

    return probs

async def fetch_fair_odds() -> list[FairMatch]:
    league_keys = [
        "soccer_uefa_champs_league",
        "soccer_uefa_europa_league",
        "soccer_uefa_europa_conference_league",
        "soccer_epl",                 
        "soccer_spain_la_liga",       
        "soccer_italy_serie_a",       
        "soccer_germany_bundesliga",  
        "soccer_france_ligue_one",    
        "soccer_efl_champ"            
    ]
    out: list[FairMatch] = []
    
    async with httpx.AsyncClient(timeout=20) as c:
        for key in league_keys:
            url = f"https://api.the-odds-api.com/v4/sports/{key}/odds"
            params = {
                "apiKey": ODDS_API_KEY,
                "regions": "eu",
                "markets": "h2h,totals",
                "bookmakers": "pinnacle",
                "oddsFormat": "decimal",
            }
            r = await c.get(url, params=params)
            if r.status_code != 200:
                continue
            data = r.json()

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
    fair = await fetch_fair_odds()
    print(f"   Uspesno ucitano {len(fair)} fer meceva.")
    
    print(f"2. Skeniram BetOle za ligu: {league_filter}...")
    betole = await scrape_betole(fair, league_filter)
    
    return await find_value(betole, fair)

def format_results(values: list[ValueBet], league_filter: str) -> str:
    if not values:
        return f"Skeniranje za ligu '{league_filter}' zavrseno. Nema value betova iznad 2% edge-a."
    lines = [f"Pronađeno {len(values)} value betova za '{league_filter}':\n"]
    for v in values:
        lines.append(f"🟢 {v.match}\n   {v.market} @ {v.betole_odd:.2f} (fer: {v.fair_odd:.2f}) -> +{v.edge}%\n")
    return "\n".join(lines)

def run_bot():
    from telegram import Update
    from telegram.ext import Application, CommandHandler, ContextTypes

    async def run_scan_command(update: Update, ctx: ContextTypes.DEFAULT_TYPE, filter_ime: str):
        await update.message.reply_text(f"⏳ Skeniram BetOle za ligu: {filter_ime}... Molim sačekajte do 5 minuta.")
        try:
            values = await scan(filter_ime)
            await update.message.reply_text(format_results(values, filter_ime))
        except Exception as e:
            await update.message.reply_text(f"❌ Greška: {e}")

    async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text(
            "Dobrodošao! Koristi sledeće komande za skeniranje:\n"
            "/sken - Skenira sve dostupne mečeve (do 8)\n"
            "/england - Engleska Premier Liga\n"
            "/spain - Španska LaLiga\n"
            "/germany - Nemačka Bundesliga\n"
            "/italy - Italijanska Serie A\n"
            "/france - Francuska Ligue 1\n"
            "/serbia - Srpska Super Liga"
        )

    async def cmd_sken(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("⏳ Skeniram sve dostupne mečeve... Molim sačekajte.")
        try:
            values = await scan("") 
            await update.message.reply_text(format_results(values, "Sve lige"))
        except Exception as e:
            await update.message.reply_text(f"❌ Greška: {e}")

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
    
    print("Bot pokrenut. Komande: /sken, /england, /spain, /germany, /italy, /france, /serbia")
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
