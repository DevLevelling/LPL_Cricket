import os
from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory
from werkzeug.utils import secure_filename
from dotenv import load_dotenv

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

try:
    from supabase import create_client
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY) if SUPABASE_URL and SUPABASE_KEY else None
except Exception:
    supabase = None

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "dev-secret")

UPLOAD_FOLDER = os.path.join(os.path.dirname(__file__), "static", "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "pdf"}
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER

# In-memory auction storage (works even without Supabase)
AUCTION_PLAYERS = {}
BIDS_BY_PLAYER = {}
NEXT_AUCTION_ID = 1

# Team budgets (fixed amounts). Adjust as needed.
TEAM_BUDGET_START = {
    "A": 30000.0,
    "B": 30000.0,
}


def compute_team_spent(team: str) -> float:
    return sum(
        p.get("sold_price") or 0
        for p in AUCTION_PLAYERS.values()
        if p.get("sold") and p.get("sold_team") == team
    )


def compute_team_remaining(team: str) -> float:
    start = TEAM_BUDGET_START.get(team, 0.0)
    return max(0.0, round(start - compute_team_spent(team), 2))


def resolve_media_url(name: str, media_url: str | None) -> str | None:
    # If already absolute or rooted, return as is
    if media_url:
        if media_url.startswith("http") or media_url.startswith("/"):
            return media_url
        # If relative filename, serve from static/uploads
        return url_for("static", filename=f"uploads/{media_url}")

    # Try by player name with common extensions
    if not name:
        return None
    safe_name = secure_filename(name).lower().replace(" ", "_")
    static_root = os.path.join(os.path.dirname(__file__), "static", "uploads")
    for ext in (".png", ".jpg", ".jpeg", ".gif"):
        candidate = os.path.join(static_root, f"{safe_name}{ext}")
        if os.path.exists(candidate):
            return url_for("static", filename=f"uploads/{safe_name}{ext}")
    return None


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def compute_strike_rate(runs: int, balls: int) -> float:
    try:
        runs = int(runs)
        balls = int(balls)
    except Exception:
        return 0.0
    if balls <= 0:
        return 0.0
    return round((runs / balls) * 100, 2)


def compute_economy(runs_conceded: int, balls_bowled: int) -> float:
    try:
        runs_conceded = int(runs_conceded)
        balls_bowled = int(balls_bowled)
    except Exception:
        return 0.0
    if balls_bowled <= 0:
        return 0.0
    overs = balls_bowled / 6.0
    if overs == 0:
        return 0.0
    return round(runs_conceded / overs, 2)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/add-player", methods=["GET", "POST"])
def add_player():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        role = request.form.get("role", "batsman").strip()
        if not name:
            flash("Player name is required.")
            return redirect(url_for("add_player"))
        # Insert into Supabase
        if supabase is None:
            flash("Database client not configured. Check SUPABASE_URL and SUPABASE_KEY in .env.")
            return redirect(url_for("add_player"))

        payload = {
            "name": name,
            "role": role,
        }
        try:
            supabase.table("players").insert(payload).execute()
            flash(f"Player '{name}' added.")
        except Exception as e:
            flash(f"Error adding player: {e}")
        return redirect(url_for("index"))

    return render_template("add_player.html")


@app.route("/add-match", methods=["GET", "POST"])
def add_match():
    if supabase is None:
        flash("Database client not configured. Check SUPABASE_URL and SUPABASE_KEY in .env.")
        return redirect(url_for("index"))

    # Fetch players for the form
    resp = supabase.table("players").select("*").order("id").execute()
    players = getattr(resp, "data", resp) or []

    if request.method == "POST":
        match_name = request.form.get("match_name", "").strip()
        if not match_name:
            flash("Match name is required.")
            return redirect(url_for("add_match"))

        # For each player, read the inputs named using the convention: runs_<id>, balls_<id>, balls_bowled_<id>, runs_conceded_<id>, wickets_<id>, maidens_<id>
        for p in players:
            pid = p.get("id")
            prefix = f"{pid}"
            # Parse inputs as nullable ints: empty string or missing => None. Explicit 0 stays 0.
            def parse_nullable_int(name):
                raw = request.form.get(name)
                if raw is None or raw == "":
                    return None
                try:
                    return int(raw)
                except Exception:
                    return None

            runs = parse_nullable_int(f"runs_{prefix}")
            balls = parse_nullable_int(f"balls_{prefix}")
            balls_bowled = parse_nullable_int(f"balls_bowled_{prefix}")
            runs_conceded = parse_nullable_int(f"runs_conceded_{prefix}")
            wickets = parse_nullable_int(f"wickets_{prefix}")
            maidens = parse_nullable_int(f"maidens_{prefix}")
            # Parse bowl type: empty => None, otherwise normalize to 'spin' or 'pace'
            raw_bowl = request.form.get(f"bowl_type_{prefix}")
            bowl_type = None
            if raw_bowl is not None and raw_bowl != "":
                raw_low = raw_bowl.strip().lower()
                if raw_low in ("spin", "pace"):
                    bowl_type = raw_low

            # If the user didn't enter any values for this player (all are None), skip processing entirely.
            if all(v is None for v in [runs, balls, balls_bowled, runs_conceded, wickets, maidens]) and bowl_type is None:
                continue

            # Check if a match entry already exists for this match_name + player
            try:
                me_resp = supabase.table("match_entries").select("*").eq("match_name", match_name).eq("player_id", pid).single().execute()
                existing_entry = getattr(me_resp, "data", me_resp)
            except Exception:
                existing_entry = None

            is_new_entry = False
            try:
                if existing_entry:
                    # Update existing entry respecting NULLs: if incoming value is None, keep existing value as-is.
                    def add_existing(existing_val, incoming_val):
                        if incoming_val is None:
                            return existing_val
                        if existing_val is None:
                            return incoming_val
                        return (existing_val or 0) + incoming_val

                    updated_entry = {
                        "runs": add_existing(existing_entry.get("runs"), runs),
                        "balls": add_existing(existing_entry.get("balls"), balls),
                        "balls_bowled": add_existing(existing_entry.get("balls_bowled"), balls_bowled),
                        "runs_conceded": add_existing(existing_entry.get("runs_conceded"), runs_conceded),
                        "wickets": add_existing(existing_entry.get("wickets"), wickets),
                        "maidens": add_existing(existing_entry.get("maidens"), maidens),
                    }
                    # If bowl_type provided, update it (overwrite existing)
                    if bowl_type is not None:
                        updated_entry["bowl_type"] = bowl_type
                    supabase.table("match_entries").update(updated_entry).eq("id", existing_entry.get("id")).execute()
                else:
                    # Insert a new match entry row, only include fields that were provided so others remain NULL in DB
                    entry = {
                        "match_name": match_name,
                        "player_id": pid,
                    }
                    if runs is not None:
                        entry["runs"] = runs
                    if balls is not None:
                        entry["balls"] = balls
                    if balls_bowled is not None:
                        entry["balls_bowled"] = balls_bowled
                    if runs_conceded is not None:
                        entry["runs_conceded"] = runs_conceded
                    if wickets is not None:
                        entry["wickets"] = wickets
                    if maidens is not None:
                        entry["maidens"] = maidens
                    if bowl_type is not None:
                        entry["bowl_type"] = bowl_type

                    supabase.table("match_entries").insert(entry).execute()
                    is_new_entry = True
            except Exception as e:
                # continue but inform user
                flash(f"Failed to save/update entry for player {p.get('name')}: {e}")

            # Update aggregated player stats
            try:
                # Re-fetch player row to get current aggregates
                r = supabase.table("players").select("*").eq("id", pid).single().execute()
                player = getattr(r, "data", r) or p

                # Recompute matches as the number of distinct match_name entries for this player
                try:
                    all_matches_resp = supabase.table("match_entries").select("match_name").eq("player_id", pid).execute()
                    all_matches = getattr(all_matches_resp, "data", all_matches_resp) or []
                    matches = len({m.get("match_name") for m in all_matches if m.get("match_name") is not None})
                except Exception:
                    # fallback to previous behaviour if query fails
                    matches = (player.get("matches") or 0) + (1 if is_new_entry else 0)
                # Add deltas only for provided fields
                total_runs = (player.get("total_runs") or 0) + (runs if runs is not None else 0)
                balls_faced = (player.get("balls_faced") or 0) + (balls if balls is not None else 0)
                # Update highest score only if runs provided
                highest_score = max(player.get("highest_score") or 0, runs) if runs is not None else (player.get("highest_score") or 0)
                # Recompute ducks as the number of matches where this player's runs == 0
                try:
                    ducks_resp = supabase.table("match_entries").select("id").eq("player_id", pid).eq("runs", 0).execute()
                    ducks_list = getattr(ducks_resp, "data", ducks_resp) or []
                    ducks = len(ducks_list)
                except Exception:
                    # fallback to previous value if query fails
                    ducks = player.get("ducks") or 0

                balls_bowled_total = (player.get("balls_bowled") or 0) + (balls_bowled if balls_bowled is not None else 0)
                runs_conceded_total = (player.get("runs_conceded") or 0) + (runs_conceded if runs_conceded is not None else 0)
                wickets_total = (player.get("wickets") or 0) + (wickets if wickets is not None else 0)
                maidens_total = (player.get("maidens") or 0) + (maidens if maidens is not None else 0)

                strike_rate = compute_strike_rate(total_runs, balls_faced)
                economy = compute_economy(runs_conceded_total, balls_bowled_total)

                update_payload = {
                    "matches": matches,
                    "total_runs": total_runs,
                    "balls_faced": balls_faced,
                    "highest_score": highest_score,
                    "ducks": ducks,
                    "balls_bowled": balls_bowled_total,
                    "runs_conceded": runs_conceded_total,
                    "wickets": wickets_total,
                    "maidens": maidens_total,
                    "strike_rate": strike_rate,
                    "economy": economy,
                }
                # If a bowl_type was provided for this submission, set/update player's bowl_type
                if bowl_type is not None:
                    update_payload["bowl_type"] = bowl_type
                supabase.table("players").update(update_payload).eq("id", pid).execute()
            except Exception as e:
                flash(f"Failed to update aggregates for {p.get('name')}: {e}")

        flash("Match entries saved and aggregates updated.")
        return redirect(url_for("leaderboard"))

    return render_template("add_match.html", players=players)


@app.route("/leaderboard")
def leaderboard():
    if supabase is None:
        flash("Database client not configured. Check SUPABASE_URL and SUPABASE_KEY in .env.")
        return redirect(url_for("index"))
    resp = supabase.table("players").select("*").execute()
    players = getattr(resp, "data", resp) or []

    # Fetch all match entries and compute bowling aggregates grouped by player and bowl_type
    me_resp = supabase.table("match_entries").select("*").execute()
    match_entries = getattr(me_resp, "data", me_resp) or []

    # Build a lookup for players by id
    players_by_id = {p.get("id"): p for p in players}

    # aggregates: {player_id: {"total": {...}, "spin": {...}, "pace": {...}}}
    aggregates = {}
    for me in match_entries:
        pid = me.get("player_id")
        if pid is None:
            continue
        bowl_type = (me.get("bowl_type") or "").lower() or None
        if pid not in aggregates:
            aggregates[pid] = {"total": {"wickets": 0, "runs_conceded": 0, "balls_bowled": 0}, "spin": {"wickets": 0, "runs_conceded": 0, "balls_bowled": 0}, "pace": {"wickets": 0, "runs_conceded": 0, "balls_bowled": 0}}

        # helper to add numbers safely (treat None as 0)
        def safe_add(d, key, val):
            if val is None:
                return
            d[key] = (d.get(key) or 0) + int(val)

        safe_add(aggregates[pid]["total"], "wickets", me.get("wickets"))
        safe_add(aggregates[pid]["total"], "runs_conceded", me.get("runs_conceded"))
        safe_add(aggregates[pid]["total"], "balls_bowled", me.get("balls_bowled"))

        if bowl_type in ("spin", "pace"):
            safe_add(aggregates[pid][bowl_type], "wickets", me.get("wickets"))
            safe_add(aggregates[pid][bowl_type], "runs_conceded", me.get("runs_conceded"))
            safe_add(aggregates[pid][bowl_type], "balls_bowled", me.get("balls_bowled"))

    # Helper to compute economy
    def compute_econ_from_agg(agg):
        balls = agg.get("balls_bowled") or 0
        runs = agg.get("runs_conceded") or 0
        if balls <= 0:
            return 0.0
        overs = balls / 6.0
        if overs == 0:
            return 0.0
        return round(runs / overs, 2)

    # Build batting leaderboard from players.total_runs
    batting = sorted(players, key=lambda x: (x.get("total_runs") or 0), reverse=True)

    # Build bowling lists using aggregates
    bowling_list = []
    spin_list = []
    pace_list = []
    for pid, agg_sets in aggregates.items():
        player = players_by_id.get(pid) or {"name": f"Player {pid}", "role": "", "matches": 0}
        total = agg_sets.get("total", {})
        total_wkts = total.get("wickets") or 0
        total_econ = compute_econ_from_agg(total)
        bowling_list.append({"id": pid, "name": player.get("name"), "role": player.get("role"), "matches": player.get("matches") or 0, "wickets": total_wkts, "economy": total_econ, "bowl_type": player.get("bowl_type")})

        spin = agg_sets.get("spin", {})
        if (spin.get("wickets") or 0) > 0:
            spin_list.append({"id": pid, "name": player.get("name"), "wickets": spin.get("wickets") or 0, "economy": compute_econ_from_agg(spin)})

        pace = agg_sets.get("pace", {})
        if (pace.get("wickets") or 0) > 0:
            pace_list.append({"id": pid, "name": player.get("name"), "wickets": pace.get("wickets") or 0, "economy": compute_econ_from_agg(pace)})

    bowling = sorted(bowling_list, key=lambda x: x.get("wickets", 0), reverse=True)
    spin_bowlers = sorted(spin_list, key=lambda x: x.get("wickets", 0), reverse=True)
    pace_bowlers = sorted(pace_list, key=lambda x: x.get("wickets", 0), reverse=True)

    return render_template("leaderboard.html", batting=batting, bowling=bowling, spin_bowlers=spin_bowlers, pace_bowlers=pace_bowlers)


# ---------------------- Auction: List & Add ----------------------
@app.route("/auction", methods=["GET", "POST"])
def auction_list():
    # Quick actions from list (bidA/bidB/confirm)
    if request.method == "POST":
        try:
            pid = int(request.form.get("pid", 0))
        except Exception:
            pid = 0
        action = request.form.get("action")
        player = AUCTION_PLAYERS.get(pid)
        if player and not player.get("sold") and action in ("bidA", "bidB", "confirm"):
            if action in ("bidA", "bidB"):
                bidder_team = "A" if action == "bidA" else "B"
                current_bids = BIDS_BY_PLAYER.get(pid, [])
                highest = max([b["amount"] for b in current_bids], default=0)
                base_price = player.get("base_price", 0) or 0.0
                # First bid uses player's base price if >0, otherwise start at 200
                amount = (base_price if base_price > 0 else 200.0) if highest == 0 else highest + 200
                remaining_budget = compute_team_remaining(bidder_team)
                if amount <= remaining_budget:
                    current_bids.append({"team": bidder_team, "amount": amount, "final": False})
                    BIDS_BY_PLAYER[pid] = current_bids
                    flash(f"Bid placed: {amount} by Team {bidder_team}.")
                else:
                    flash(f"Bid exceeds Team {bidder_team}'s remaining budget ({remaining_budget}).")
            elif action == "confirm":
                if player["final_rounds_left"] > 0:
                    player["final_rounds_left"] -= 1
                current_bids = BIDS_BY_PLAYER.get(pid, [])
                if player["final_rounds_left"] == 0:
                    winning_bid = max(current_bids, key=lambda b: b["amount"]) if current_bids else None
                    if winning_bid:
                        player["sold"] = True
                        player["sold_team"] = winning_bid["team"]
                        player["sold_price"] = winning_bid["amount"]
                        player["unsold"] = False
                        flash(f"SOLD to Team {player['sold_team']} for {player['sold_price']}")
                    else:
                        player["unsold"] = True
                        flash("Player UNSOLD - no bids.")
                else:
                    flash(f"Confirm clicked. Final rounds left: {player['final_rounds_left']}")

    # Summaries for cards
    players_raw = sorted(AUCTION_PLAYERS.values(), key=lambda p: p["id"], reverse=True)
    players = []
    for p in players_raw:
        enriched = dict(p)
        enriched["img_url"] = resolve_media_url(p.get("name", ""), p.get("media_url"))
        players.append(enriched)
    team_a_remaining = compute_team_remaining("A")
    team_b_remaining = compute_team_remaining("B")
    return render_template(
        "auction_list.html",
        players=players,
        team_a_remaining=team_a_remaining,
        team_b_remaining=team_b_remaining,
        team_a_budget=TEAM_BUDGET_START.get("A", 0),
        team_b_budget=TEAM_BUDGET_START.get("B", 0),
    )


@app.route("/auction/add", methods=["GET", "POST"])
def auction_add():
    global NEXT_AUCTION_ID
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        # Base price is optional; default to 0 (team budget is handled separately)
        base_price = float(request.form.get("base_price", 0) or 0)
        image_path = request.form.get("image_path", "").strip()
        
        # Use image from static/uploads/{name}.png if path provided, otherwise try name-based lookup
        media_url = None
        if image_path:
            # If path provided, use it directly
            if image_path.startswith("/") or image_path.startswith("http"):
                media_url = image_path
            else:
                media_url = url_for("static", filename=f"uploads/{image_path}")
        else:
            # Try name-based lookup: static/uploads/{name}.png
            safe_name = secure_filename(name).lower().replace(" ", "_")
            potential_path = f"uploads/{safe_name}.png"
            full_path = os.path.join(os.path.dirname(__file__), "static", potential_path)
            if os.path.exists(full_path):
                media_url = url_for("static", filename=potential_path)

        if not name:
            flash("Player name is required for auction.")
            return redirect(url_for("auction_add"))

        auction_player = {
            "id": NEXT_AUCTION_ID,
            "name": name,
            "base_price": base_price,
            "media_url": media_url,  # image path
            "final_rounds_left": 3,
            "sold": False,
            "sold_team": None,
            "sold_price": None,
            "unsold": False,
        }
        AUCTION_PLAYERS[NEXT_AUCTION_ID] = auction_player
        BIDS_BY_PLAYER[NEXT_AUCTION_ID] = []
        NEXT_AUCTION_ID += 1

        flash("Auction player added.")
        return redirect(url_for("auction_list"))

    return render_template("auction_add.html")


@app.route('/uploads/<path:filename>')
def uploaded_file(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename)


# ---------------------- Auction: Detail & Bidding ----------------------
@app.route("/auction/<int:pid>", methods=["GET", "POST"])
def auction_detail(pid: int):
    player = AUCTION_PLAYERS.get(pid)
    if not player:
        flash("Auction player not found.")
        return redirect(url_for("auction_list"))

    if request.method == "POST" and not player["sold"]:
        action = request.form.get("action")
        if action in ("bidA", "bidB"):
            bidder_team = "A" if action == "bidA" else "B"
            
            # Auto-increment logic: base amount + 200 per bid
            current_bids = BIDS_BY_PLAYER.get(pid, [])
            highest = max([b["amount"] for b in current_bids], default=0)
            base_price = player.get("base_price", 0)
            
            # Calculate next bid: base_price + (200 * number_of_bids)
            if highest == 0:
                # First bid: use base_price if > 0, otherwise start at 200
                amount = base_price if base_price > 0 else 200.0
            else:
                # Increment by 200 from highest bid
                amount = highest + 200

            remaining_budget = compute_team_remaining(bidder_team)
            if amount > remaining_budget:
                flash(f"Bid exceeds Team {bidder_team}'s remaining budget ({remaining_budget}).")
                return redirect(url_for("auction_detail", pid=pid))

            bid = {"team": bidder_team, "amount": amount, "final": False}
            current_bids.append(bid)
            BIDS_BY_PLAYER[pid] = current_bids
            flash(f"Bid placed: {amount} by Team {bidder_team}.")

        elif action == "confirm":
            if player["final_rounds_left"] > 0:
                player["final_rounds_left"] -= 1
            current_bids = BIDS_BY_PLAYER.get(pid, [])
            if player["final_rounds_left"] == 0:
                winning_bid = max(current_bids, key=lambda b: b["amount"]) if current_bids else None
                if winning_bid:
                    player["sold"] = True
                    player["sold_team"] = winning_bid["team"]
                    player["sold_price"] = winning_bid["amount"]
                    player["unsold"] = False
                    flash(f"SOLD to Team {player['sold_team']} for {player['sold_price']}")
                else:
                    player["unsold"] = True
                    flash("Player UNSOLD - no bids.")
            else:
                flash(f"Confirm clicked. Final rounds left: {player['final_rounds_left']}")

        return redirect(url_for("auction_detail", pid=pid))

    bids = list(reversed(BIDS_BY_PLAYER.get(pid, [])))  # newest first
    team_a_remaining = compute_team_remaining("A")
    team_b_remaining = compute_team_remaining("B")
    others_raw = [p for p in AUCTION_PLAYERS.values() if p.get("id") != pid and not p.get("sold")]
    others = []
    for op in others_raw:
        enriched = dict(op)
        enriched["img_url"] = resolve_media_url(op.get("name", ""), op.get("media_url"))
        others.append(enriched)
    player_img_url = resolve_media_url(player.get("name", ""), player.get("media_url"))
    return render_template(
        "auction_detail.html",
        player=player,
        bids=bids,
        team_a_remaining=team_a_remaining,
        team_b_remaining=team_b_remaining,
        team_a_budget=TEAM_BUDGET_START.get("A", 0),
        team_b_budget=TEAM_BUDGET_START.get("B", 0),
        others=sorted(others, key=lambda x: x["id"], reverse=True),
        player_img_url=player_img_url,
    )


# ---------------------- Teams ----------------------
@app.route("/teams")
def teams():
    team_a_raw = [p for p in AUCTION_PLAYERS.values() if p.get("sold") and p.get("sold_team") == "A"]
    team_b_raw = [p for p in AUCTION_PLAYERS.values() if p.get("sold") and p.get("sold_team") == "B"]
    team_a = []
    for p in team_a_raw:
        enriched = dict(p)
        enriched["img_url"] = resolve_media_url(p.get("name", ""), p.get("media_url"))
        team_a.append(enriched)
    team_b = []
    for p in team_b_raw:
        enriched = dict(p)
        enriched["img_url"] = resolve_media_url(p.get("name", ""), p.get("media_url"))
        team_b.append(enriched)
    return render_template("teams.html", team_a=team_a, team_b=team_b)


if __name__ == "__main__":
    app.run(debug=True)
