import logging
import pandas 
import requests
import urllib3
import yaml
import re
import click
from io import StringIO
from math import isfinite
from numbers import Real
from datetime import datetime, timedelta
import os
import shutil
from barometer import __doc__
from barometer.paths import get_config_file, get_app_dir, get_data_dir, get_archive_dir, get_graphs_dir, get_logs_dir
from barometer.graphs import  generate_area_graph, generate_daily_summary, generate_dashboard, generate_distribution, generate_graph, generate_line_graph, generate_rate_of_change, generate_smooth_graph
from barometer.data import load_data, readings_lock, setup_logging
from barometer.actions import  archive_old_data, get_latest_reading, get_statistics, scrape_single_reading
# disable SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _parse_pressure_pa(value):
    if isinstance(value, str):
        # The SAX2V1S also reports the setting as "Pressure = 96231".
        match = re.fullmatch(
            r'(?:Pressure\s*=\s*)?([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.0+)?(?:\s*Pa)?',
            value.strip(), re.IGNORECASE,
        )
        if match is None:
            return None
        pressure = int(match.group(1).replace(',', ''))
    elif isinstance(value, Real) and not isinstance(value, bool) and isfinite(value):
        pressure = int(value)
        if pressure != value:
            return None
    else:
        return None
    return pressure if pressure > 0 else None


class BarometerScraper:
    def __init__(self, config_file=None):
        # load config file
        if config_file is None:
            config_file = get_config_file()
        
        with open(config_file, 'r') as file:
            config = yaml.safe_load(file)
        
        # set values from config
        self.url = config['url']
        self.username = config['username']
        self.password = config['password']
        self.session = requests.Session()
        self.session.verify = False
    
    def login(self):
        #connect to router
        try: 
            response = self.session.get(
                self.url, 
                auth=(self.username, self.password), 
                timeout=10
            )
            
            if response.status_code == 200:
                return response
            elif response.status_code == 401:
                logging.error("Authentication failed, check username/password")
                return None
            else:
                logging.error(f"Failed to access page. Status code: {response.status_code}")
                return None
                
        except requests.exceptions.RequestException as e:
            logging.error(f"Connection error: {e}")
            return None
    
    def extract_barometer_value(self, html_content):
        # extract the barometer pressure value using pandas
        try:
            # Validate thousands separators before removing them.
            tables = pandas.read_html(StringIO(html_content), thousands=None)
            
            if not tables:
                logging.error("No tables found")
                return None
            
            df = tables[0]
            barometer_row = df[df['Field'] == 'Barometer Value']
            
            if barometer_row.empty:
                logging.error("Could not find 'Barometer Value' in table")
                return None
            
            setting_value = barometer_row['Setting'].iloc[0]
            pressure = _parse_pressure_pa(setting_value)
            if pressure is None:
                logging.error(f"Could not parse pressure from: {setting_value}")
            return pressure
            
        except Exception as e:
            logging.error(f"Error parsing HTML: {e}")
            return None
    
    def save_reading(self, pressure):
        # save pressure reading to CSV file
        # locked so a concurrent scrape and background thread can't interleave writes
        data_file = get_data_dir() / 'readings.csv'
        timestamp = datetime.now().isoformat()

        data = {
            'timestamp': [timestamp],
            'pressure_pa': [pressure],
            'pressure_hpa': [pressure / 100]
        }
        df = pandas.DataFrame(data)

        with readings_lock(), open(data_file, 'a', newline='') as f:
            df.to_csv(f, header=f.tell() == 0, index=False)
            f.flush()
            os.fsync(f.fileno())

        return True









# CLI Commands

@click.group()
@click.option('--verbose', '-v', is_flag=True, help='Enable verbose logging')
@click.pass_context
def cli(ctx, verbose):
    """Read air pressure from Spectrum routers.

    Use --help on any command to see its options.
    """
    ctx.ensure_object(dict)
    ctx.obj['verbose'] = verbose
    setup_logging(verbose)

@cli.command()
def version():
    """Show version information"""
    click.echo(f"spectrum-barometer version {__version__}! (Its u actually using this that made it get this far!) Fuck Spectrum!")


@cli.command()
@click.option('--show', is_flag=True, help='Show current configuration')
@click.pass_context
def config(ctx, show):
    """Manage configuration file"""
    config_file = get_config_file()
    
    if show:
        if config_file.exists():
            with open(config_file, 'r') as f:
                cfg = yaml.safe_load(f)
            click.echo("\nCurrent Configuration:")
            click.echo("="*50)
            click.echo(f"URL: {cfg.get('url', 'Not set')}")
            click.echo(f"Username: {cfg.get('username', 'Not set')}")
            click.echo(f"Password: {'*' * len(cfg.get('password', '')) if cfg.get('password') else 'Not set'}")
            click.echo(f"\nConfig location: {config_file}")
        else:
            click.echo(f"No config file found at: {config_file}")
            click.echo("Run 'barometer config' to create one")
        return
    
    click.echo("Configuration Setup")
    click.echo("="*50)
    
    if config_file.exists():
        click.echo(f"\nConfig file already exists at: {config_file}")
        if not click.confirm("Overwrite existing configuration?"):
            click.echo("Configuration unchanged")
            return
    
    url = click.prompt("Router URL", default="https://192.168.1.1/cgi-bin/warehouse.cgi")
    username = click.prompt("Username", default="ThylacineGone")
    password = click.prompt("Password", default="4p@ssThats10ng")
    
    config_data = {
        'url': url,
        'username': username,
        'password': password
    }
    
    with open(config_file, 'w') as f:
        yaml.dump(config_data, f, default_flow_style=False)
    
    click.echo(f"\nConfiguration saved to: {config_file}")
    click.echo("You can now run: barometer test")


@cli.command()
@click.pass_context
def info(ctx):
    """Show data locations and project setup."""
    click.echo("\nBarometer Project Information")
    click.echo("="*50)
    
    app_dir = get_app_dir()
    click.echo(f"App directory: {app_dir}")
    
    config_file = get_config_file()
    if config_file.exists():
        click.echo(f"\nConfig file: {config_file}")
    else:
        click.echo(f"\nConfig file: NOT FOUND")
        click.echo(f"  Run 'barometer config' to create at: {config_file}")
    
    data_file = get_data_dir() / 'readings.csv'
    if data_file.exists():
        size = data_file.stat().st_size / 1024
        click.echo(f"\nData file: {data_file} ({size:.1f} KB)")
        df = load_data()
        if df is not None and not df.empty:
            click.echo(f"  - {len(df)} readings")
            click.echo(f"  - From {df['timestamp'].min()} to {df['timestamp'].max()}")
    else:
        click.echo(f"\nData file: NOT FOUND")
        click.echo(f"  Run 'barometer scrape' to start collecting")
    
    graphs_dir = get_graphs_dir()
    graphs = list(graphs_dir.glob('*.png'))
    click.echo(f"\nGraphs directory: {graphs_dir}")
    if graphs:
        click.echo(f"  - {len(graphs)} graph(s)")
        for g in graphs:
            click.echo(f"    - {g.name}")
    else:
        click.echo(f"  - No graphs yet (run 'barometer graph' to create)")
    
    log_file = get_logs_dir() / 'barometer.log'
    if log_file.exists():
        size = log_file.stat().st_size / 1024
        click.echo(f"\nLog file: {log_file} ({size:.1f} KB)")
    else:
        click.echo(f"\nLog file: {get_logs_dir() / 'barometer.log'}")
        click.echo(f"  - Will be created on first run")
    
    archive_dir = get_archive_dir()
    if archive_dir.exists():
        archive_files = list(archive_dir.rglob('*.csv'))
        if archive_files:
            click.echo(f"\nArchives: {archive_dir}")
            click.echo(f"  - {len(archive_files)} archive file(s)")






@cli.command()
@click.pass_context
def test(ctx):
    """Test connection to router and data extraction"""
    click.echo("Testing connection to router...")
    
    try:
        scraper = BarometerScraper()
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as e:
        raise click.ClickException(f"Could not load router configuration: {e}") from e
    click.echo("Config loaded")

    response = scraper.login()
    if response is None:
        raise click.ClickException("Connection failed. Check the log for details.")
    click.echo("Connection successful")

    pressure = scraper.extract_barometer_value(response.text)
    if not pressure:
        raise click.ClickException("Failed to extract pressure from the router response.")
    click.echo("Data extraction successful")
    click.echo(f"\nCurrent pressure: {pressure} Pa ({pressure/100:.2f} hPa)")
    click.echo("\n All tests passed!")


@cli.command()
@click.pass_context
def scrape(ctx):
    """Collect and save a single pressure reading."""
    
    click.echo("Performing single scrape...")
    
    result = scrape_single_reading()
    
    if not result['success']:
        raise click.ClickException(result['message'])
    click.echo(result['message'])

@cli.command()
@click.option('--days', '-d', default=7, show_default=True, help='Number of days to display')
@click.option('--output', '-o',  show_default=True, help='Output file path')
@click.option('--type', '-t', 'graph_type', 
              type=click.Choice(['line', 'smooth', 'area', 'daily', 'distribution', 'change', 'dashboard', 'all'], 
                               case_sensitive=False),
              default='dashboard', show_default=True,
              help='Type of graph to generate')
@click.option('--archives', '-a', is_flag=True, help='Include archived data in graph')
@click.pass_context
def graph(ctx, days, output, graph_type, archives):
    """Graph stored pressure readings.

    The default dashboard combines several plots. Choose line for a basic time
    series, smooth for a moving average, or area for a filled time series.

    Use daily for the minimum, maximum, and average by day, distribution for a
    histogram, or change for the hourly rate of change. Use all to write every
    graph type to a separate file.
    """
    
    description = 'all graphs' if graph_type == 'all' else f'{graph_type} graph'
    archives_note = ' (including archives)' if archives else ''
    click.echo(f"Generating {description} for the last {days} days{archives_note}...")
    
    try:
        result = generate_graph(days, output, graph_type, include_archives=archives)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if graph_type == 'all':
        click.echo(f"Generated {len(result)} graphs in {result[0].parent.absolute()}")
    else:
        click.echo("Graph generated successfully")
        click.echo(f"Location: {result.absolute()}")

@cli.command()
@click.option('--keep-days', '-k', default=90, show_default=True, help='Keep data from last N days')
@click.confirmation_option(prompt='This will move old logs and data to archive. Continue?')
@click.pass_context
def archive(ctx, keep_days):
    """Archive old logs and data"""
    
    click.echo(f"Archiving data older than {keep_days} days...")
    
    result = archive_old_data(keep_days)
    
    if not result['success']:
        raise click.ClickException(result['message'])
    click.echo(result['message'])
    if result['archive_path']:
        click.echo(f"Archive location: {result['archive_path']}")

@cli.command()
@click.pass_context
def stats(ctx):
    """Show statistics about collected data"""
    
    stats = get_statistics(include_archives=False)
    
    if stats is None:
        click.echo("No data available")
        return
    
    click.echo("\nStatistics\n" + "="*50)
    click.echo(f"Total readings: {stats['total_readings']}")
    click.echo(f"First reading: {stats['first_reading']}")
    click.echo(f"Last reading: {stats['last_reading']}")
    click.echo(f"Duration: {stats['duration_days']} days")
    
    click.echo(f"\nPressure Statistics (hPa)\n" + "="*50)
    p = stats['pressure']
    click.echo(f"Current: {p['current']:.2f}")
    click.echo(f"Average: {p['average']:.2f}")
    click.echo(f"Minimum: {p['minimum']:.2f}")
    click.echo(f"Maximum: {p['maximum']:.2f}")
    click.echo(f"Range: {p['range']:.2f}")
    
    if 'last_24h' in stats:
        click.echo(f"\nLast 24 Hours\n" + "="*50)
        h24 = stats['last_24h']
        click.echo(f"Readings: {h24['readings']}")
        click.echo(f"Average: {h24['average']:.2f} hPa")
        click.echo(f"Change: {h24['change']:+.2f} hPa")



# web gui
@cli.command()
@click.option("--port", type=click.IntRange(1, 65535), default=5888, show_default=True,
              help="Port for the local web dashboard.")
def web(port):
    """Run local web dashboard"""
    from web.app import create_app

    app = create_app()
    click.echo(f"Web UI running at http://127.0.0.1:{port}")
    app.run(host="127.0.0.1", port=port)





@cli.command()
@click.option('--interval', '-i', type=click.IntRange(min=1), default=300, show_default=True, help='Interval between readings in seconds')
@click.pass_context
def start(ctx, interval):
    """Start monitoring (runs in foreground)"""
    
    from barometer.background import start_monitoring, stop_monitoring

    result = start_monitoring(interval)
    
    if not result['success']:
        raise click.ClickException(result['message'])
    click.echo(f"✓ {result['message']}")
    click.echo(f"  PID: {result['pid']}")
    click.echo("\nMonitoring started. Press Ctrl+C to stop...")

    try:
        result['finished'].wait()
    except KeyboardInterrupt:
        click.echo("\n\nStopping monitoring...")
        stopped = stop_monitoring(run_id=result['run_id'])
        if not stopped['success']:
            raise click.ClickException(stopped['message'])
        click.echo(stopped['message'])
        result['finished'].wait()


@cli.command()
@click.pass_context
def stop(ctx):
    """Stop background monitoring"""

    from barometer.background import stop_monitoring

    result = stop_monitoring()
    
    if not result['success']:
        raise click.ClickException(result['message'])
    click.echo(f"✓ {result['message']}")

if __name__ == "__main__":
    cli(obj={})
