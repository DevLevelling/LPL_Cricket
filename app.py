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
            runs = int(request.form.get(f"runs_{prefix}", 0) or 0)
            balls = int(request.form.get(f"balls_{prefix}", 0) or 0)
            balls_bowled = int(request.form.get(f"balls_bowled_{prefix}", 0) or 0)
            runs_conceded = int(request.form.get(f"runs_conceded_{prefix}", 0) or 0)
            wickets = int(request.form.get(f"wickets_{prefix}", 0) or 0)
            maidens = int(request.form.get(f"maidens_{prefix}", 0) or 0)

            # Insert a match entry row
            entry = {
                "match_name": match_name,
                "player_id": pid,
                "runs": runs,
                "balls": balls,
                "balls_bowled": balls_bowled,
                "runs_conceded": runs_conceded,
                "wickets": wickets,
                "maidens": maidens,
            }
            try:
                supabase.table("match_entries").insert(entry).execute()
            except Exception as e:
                # continue but inform user
                flash(f"Failed to save entry for player {p.get('name')}: {e}")

            # Update aggregated player stats
            try:
                # Re-fetch player row to get current aggregates
                r = supabase.table("players").select("*").eq("id", pid).single().execute()
                player = getattr(r, "data", r) or p

                matches = (player.get("matches") or 0) + 1
                total_runs = (player.get("total_runs") or 0) + runs
                balls_faced = (player.get("balls_faced") or 0) + balls
                highest_score = max(player.get("highest_score") or 0, runs)
                ducks = (player.get("ducks") or 0) + (1 if runs == 0 else 0)

                balls_bowled_total = (player.get("balls_bowled") or 0) + balls_bowled
                runs_conceded_total = (player.get("runs_conceded") or 0) + runs_conceded
                wickets_total = (player.get("wickets") or 0) + wickets
                maidens_total = (player.get("maidens") or 0) + maidens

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
    resp = supabase.table("players").select("*").order("total_runs", desc=True).execute()
    players = getattr(resp, "data", resp) or []
    return render_template("leaderboard.html", players=players)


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
