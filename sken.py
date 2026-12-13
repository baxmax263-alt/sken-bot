"""Value scanner za BetOle - Maximum na Renderu (10 meceva)."""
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

async def safe_process_match(page, current_match, home, away, league_name, fair_matches, matches_list):
    """Sigurno procesira jedan mec sa strogim timeoutom."""
    try:
        # Klik sa timeoutom od 15 sekundi
        await asyncio.wait_for(current_match.click(force=True), timeout=15.0)
        
        # Cekamo da se ucitaju kvote (max 5s)
        await asyncio.wait_for(page.wait_for_timeout(5000), timeout=8.0)
        
        text = await page.inner_text("body")
        odds = extract_odds(text)
        
        if odds:
            matches_list.append(BetoleMatch(home, away, league_name, odds))
            print(f"    UZETE KVOTE: {list(odds.keys())}")
            return True
        return False
    except asyncio.TimeoutError:
        print(f"    TIMEOUT pri ucitavanju meca. Preskacem.")
        return False
    except Exception as e:
        print(f"    Greska: {e}")
        return False

async def scrape_betole(fair_matches: list[FairMatch]) -> list[BetoleMatch]:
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
            # DUZI TIMEOUT za ucitavanje pocetne stranice (60s)
            page.set_default_timeout(60000) 
            await page.route("**/*", route_intercept)
            
            # --- FAZA 1: 6 meceva sa pocetne strane ---
            print("FAZA 1: Otvaram BetOle pocetnu stranicu...")
            await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
            
            print("Cekam mec...")
            await page.wait_for_selector("ds-promo-match-prematch", state="attached")
            await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
            await page.wait_for_timeout(2000)
            
            mecevi = page.locator("ds-promo-match-prematch")
            count = await mecevi.count()
            print(f"Faza 1: pronasao sam {count} meceva na pocetnoj.")
            
            for i in range(min(count, 6)):
                try:
                    current_match = mecevi.nth(i)
                    teams = await current_match.locator(".es-match-teams-item").all_inner_texts()
                    if len(teams) < 2: continue
                    
                    home = teams[0].strip()
                    away = teams[1].strip()
                    
                    print(f"  Pocetna ({i+1}/6): {home} vs {away}")
                    
                    fm = next((f for f in fair_matches if match_names(home, away, f.home, f.away)), None)
                    
                    if fm:
                        print(f"  --> POKLOPLJENO: {fm.home} vs {fm.away}")
                        success = await safe_process_match(page, current_match, home, away, "Overview", fair_matches, matches)
                        
                        # Vracamo se na pocetnu
                        await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
                        await page.wait_for_selector("ds-promo-match-prematch", state="attached")
                        await page.wait_for_timeout(1500)
                        await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                        
                        gc.collect()  # Cistimo memoriju
                        
                        mecevi = page.locator("ds-promo-match-prematch")
                except Exception as e:
                    print(f"  Preskacem (pocetna): {e}")
                    continue
            
            print(f"FAZA 1 zavrsena. Ukupno pronadjeno do sada: {len(matches)} value betova.")
            
            # --- FAZA 2: 4 meca iz Premier Lige ---
            print("FAZA 2: Pokusavam Premier Ligu za jos 4 meca...")
            gc.collect()
            
            try:
                await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
                await page.wait_for_selector("ds-promo-match-prematch", state="attached")
                await page.wait_for_timeout(1500)
                await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                
                # Trazimo Premier Ligu
                print("  Trazim Premier Ligu...")
                liga_link = page.get_by_text("Premier Liga", exact=False).first
                await asyncio.wait_for(liga_link.click(force=True), timeout=15.0)
                await page.wait_for_timeout(3000)
                await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                
                mecevi_pl = page.locator("ds-promo-match-prematch")
                count_pl = await mecevi_pl.count()
                print(f"  U Premier Ligi pronasao sam {count_pl} meceva. Uzimam do 4.")
                
                for i in range(min(count_pl, 4)):
                    try:
                        current_match = mecevi_pl.nth(i)
                        teams = await current_match.locator(".es-match-teams-item").all_inner_texts()
                        if len(teams) < 2: continue
                        
                        home = teams[0].strip()
                        away = teams[1].strip()
                        
                        print(f"  PL ({i+1}/4): {home} vs {away}")
                        
                        fm = next((f for f in fair_matches if match_names(home, away, f.home, f.away)), None)
                        
                        if fm:
                            print(f"  --> POKLOPLJENO: {fm.home} vs {fm.away}")
                            await safe_process_match(page, current_match, home, away, "Premier Liga", fair_matches, matches)
                            
                            # Vracamo se u Premier Ligu
                            await page.goto("https://www.betole.ba/sport/S/overview", wait_until="domcontentloaded")
                            await page.wait_for_selector("ds-promo-match-prematch", state="attached")
                            await page.wait_for_timeout(1500)
                            await page.evaluate("document.querySelectorAll('ion-modal').forEach(el => el.remove());")
                            
                            # Ponovo ulazimo u Premier Ligu
                            try:
                                liga_link = page.get_by_text("Premier Liga", exact=False).first
                                await asyncio.wait_for(liga_link.click(force=True), timeout=15.0)
                                await page.wait_for_timeout(2000)
                            except: pass
                            
                            gc.collect()
                            mecevi_pl = page.locator("ds-promo-match-prematch")
                    except Exception as e:
                        print(f"  Preskacem (PL): {e}")
                        continue
                        
            except Exception as e:
                print(f"FAZA 2 nije uspela (prelazim na kraj): {e}")
            
            print(f"UKUPNO zavrseno. Skenirano value betova: {len(matches)}")
            
            await browser.close()
        except Exception as ex:
            print(f"Kriticna greska: {ex}")
            return []
            
    return matches

def calculate_all_markets_probs(p_1, p_x, p_2, p_over25):
    total_goals = 2.6
    if p_over25 > 0.05 and p_over25 < 0.95:
        total_goals = -math.log(1 - p_over25) / 0.2 if p_over25 < 0.5 else 2.5 + (p_over25 - 0.5) * 2
    
    home_strength = p_1 / (p_1 + p_2) if (p_1 + p_2) > 0 else 0.5
    lambda_home = total_goals * home_strength
    lambda_away = total_goals * (1 - home_strength)

    probs = {}
    probs["1"] = p_1
    probs["X"] = p_x
    probs["2"] = p_2
    probs["over15"] = 1 - poisson_cdf(1, total_goals)
    probs["over25"] = 1 - poisson_cdf(2, total_goals)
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
                p_over25 = 0.5 
                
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
                                    p_over25 = 1 / line["price"]
                                    under = next((o for o in mkt["outcomes"] if o["name"] == "Under" and abs(o.get("point", 0) - 2.5) < 0.01), None)
                                    if under:
                                        p_under = 1 / under["price"]
                                        p_over25 = p_over25 / (p_over25 + p_under)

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
                    match=f"{bm.home} vs {bm.away}",
                    market=market.upper(),
                    betole_odd=betole_odd,
                    fair_odd=round(fair_odd, 2),
                    edge=round(edge * 100, 2),
                ))
    return sorted(results, key=lambda v: v.edge, reverse=True)

async def scan() -> list[ValueBet]:
    print("1. Preuzimam fer kvote sa API-ja...")
    fair = await fetch_fair_odds()
    print(f"   Uspesno ucitano {len(fair)} fer meceva.")
    
    print("2. Skeniram BetOle (cilj: 10 meceva)...")
    betole = await scrape_betole(fair)
    
    return await find_value(betole, fair)

def format_results(values: list[ValueBet]) -> str:
    if not values:
        return "Skeniranje zavrseno. Nema value betova iznad 2% edge-a."
    lines = [f"Pronađeno {len(values)} value betova:\n"]
    for v in values:
        lines.append(f"🟢 {v.match}\n   {v.market} @ {v.betole_odd:.2f} (fer: {v.fair_odd:.2f}) -> +{v.edge}%\n")
    return "\n".join(lines)

def run_bot():
    from telegram import Update
    from telegram.ext import Application, CommandHandler, ContextTypes

    async def cmd_sken(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("⏳ Skeniram BetOle (cilj 10 mečeva)... Ovo može potrajati do 10 minuta.")
        try:
            values = await scan()
            await update.message.reply_text(format_results(values))
        except Exception as e:
            await update.message.reply_text(f"❌ Greška: {e}")

    async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        await update.message.reply_text("Posalji /sken za skeniranje value betova.")

    request = HTTPXRequest(connect_timeout=900, read_timeout=900, write_timeout=900)
    
    print("Cekam 5 sekundi da se stari proces ugasi...")
    time.sleep(5)
    
    app = Application.builder().token(TELEGRAM_TOKEN).request(request).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("sken", cmd_sken))
    print("Bot pokrenut. Komanda: /sken")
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
