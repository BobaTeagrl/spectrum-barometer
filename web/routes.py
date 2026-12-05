from flask import Blueprint, render_template, send_from_directory, redirect, url_for, flash, request
from barometer import __version__
from barometer.graphs import generate_graph, graph_filename
from barometer.paths import get_graphs_dir
from barometer.actions import archive_old_data, get_statistics, get_latest_reading, scrape_single_reading
from time import time_ns
from barometer.background import start_monitoring, stop_monitoring, get_monitor_info

bp = Blueprint("main", __name__)


@bp.context_processor
def version_context():
    return {'version': __version__}


@bp.route("/")
def dashboard():
    theme = request.args.get("theme", "dark")
    latest = get_latest_reading()
    graphs_dir = get_graphs_dir()
    graphs = []
    for kind in ('dashboard', 'line', 'smooth', 'area', 'daily', 'distribution', 'change'):
        filename = graph_filename(kind)
        if kind == 'dashboard' and not (graphs_dir / filename).is_file():
            filename = 'pressure_dashboard.png'  # Older All Graphs output.
        if (graphs_dir / filename).is_file():
            label = 'Rate of Change' if kind == 'change' else kind.title()
            graphs.append((label, filename))
    monitor_info = get_monitor_info() 

    return render_template(
        "dashboard.html",
        latest=latest,
        graphs=graphs,
        theme=theme,
        graph_ts=time_ns(),
        monitor=monitor_info,
        can_control_monitor=True, 
    )

@bp.route("/graph/<name>")
def graph_file(name):
    
    return send_from_directory(get_graphs_dir(), name)


@bp.route("/generate", methods=["POST"])
def generate():
    theme = request.form.get("theme", "dark")
    days = request.form.get("days", 7, type=int)
    graph_type = request.form.get("graph_type", "dashboard")
    
    try:
        result = generate_graph(days=days, graph_type=graph_type, theme=theme,
                                include_archives=request.form.get('include_archives') == '1')
        if graph_type == 'all':
            flash(f"Generated {len(result)} graphs successfully!", "success")
        else:
            flash(f"{graph_type.title()} graph generated successfully!", "success")
    except Exception as e:
        flash(f"Error generating graph: {e}", "error")

    return redirect(url_for("main.dashboard"))


@bp.route("/scrape", methods=["POST"])
def scrape():
    
    result = scrape_single_reading()
    
    if result['success']:
        flash(result['message'], "success")
    else:
        flash(result['message'], "error")
    
    return redirect(url_for("main.dashboard"))


@bp.route("/archive", methods=["POST"])
def archive():
    keep_days = request.form.get("keep_days", 90, type=int)
    
    result = archive_old_data(keep_days=keep_days)
    
    if result['success']:
        flash(result['message'], "success")
    else:
        flash(result['message'], "error")
    
    return redirect(url_for("main.dashboard"))


@bp.route("/stats")
def stats():
   
    stats_data = get_statistics(include_archives=False)
    
    return render_template("stats.html", stats=stats_data)


@bp.route("/monitor/start", methods=["POST"])
def monitor_start():
    interval = request.form.get('interval', type=int) if 'interval' in request.form else 300
    
    result = start_monitoring(interval)
    
    if result['success']:
        flash(result['message'], "success")
    else:
        flash(result['message'], "error")
    
    return redirect(url_for("main.dashboard"))


@bp.route("/monitor/stop", methods=["POST"])
def monitor_stop():
    result = stop_monitoring()

    if result['success']:
        flash(result['message'], "success")
    else:
        flash(result['message'], "error")

    return redirect(url_for("main.dashboard"))
