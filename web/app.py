from flask import Flask
import atexit
import signal
import sys

def create_app():
    app = Flask(__name__)
    
    app.config['SECRET_KEY'] = 'changebeforerealeaseordie'
    
    from web.routes import bp
    app.register_blueprint(bp)
    
    from barometer.background import stop_owned_monitor
    atexit.register(stop_owned_monitor)

    # Handle Ctrl+C gracefully
    def signal_handler(sig, frame):
        sys.exit(0)
    
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    return app