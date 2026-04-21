import sys
import os

# Add the 'Backend' directory to the Python path
# This ensures that imports and file access work as they do in `run.py`
backend_dir = os.path.dirname(os.path.abspath(__file__))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

# Now, change the current working directory to the 'Backend' directory
os.chdir(backend_dir)

import os
import sys
import time
import signal
import threading
from datetime import datetime, timedelta
from flask import Flask, jsonify
from flask_cors import CORS
from apscheduler.schedulers.background import BackgroundScheduler
from scheduler import scheduled_job  # Import the job directly
from apscheduler.triggers.interval import IntervalTrigger

app = Flask(__name__)

# Configure CORS with proper settings
CORS(app, resources={
    r"/api/*": {
        "origins": [
            "http://localhost:3000",  # Next.js development server
            "http://127.0.0.1:3000",  # Alternative local address
        ],
        "methods": ["GET", "POST", "OPTIONS"],
        "allow_headers": ["Content-Type"]
    }
})

# Constants
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
NEXT_RELOAD_FILE = os.path.join(BASE_DIR, 'next_reload.txt')
RUN_LOCK = threading.Lock()

def write_next_reload_time(next_time: datetime):
    """Write the next reload time to the file"""
    try:
        with open(NEXT_RELOAD_FILE, 'w') as f:
            f.write(next_time.isoformat())
        print(f"[Scheduler] ✅ Successfully wrote next reload time")
    except Exception as e:
        print(f"[Scheduler] ❌ Error writing reload time: {e}")

def run_scheduler_job(source: str = "scheduled"):
    """Run the scheduler job"""
    if not RUN_LOCK.acquire(blocking=False):
        print(f"[Scheduler] ⏭️ Skipping {source} run because another execution is in progress")
        return None

    try:
        # Run the job directly
        scheduled_job()
        print("[Scheduler] ✅ Job completed successfully")
        
        # Calculate and store next reload time
        next_time = datetime.now() + timedelta(minutes=5)
        write_next_reload_time(next_time)
        
        return True
    except Exception as e:
        print(f"[Scheduler] ❌ Error running job: {e}")
        return False
    finally:
        RUN_LOCK.release()

@app.route('/api/scheduler/next-reload', methods=['GET'])
def get_next_reload():
    """Get the next scheduled reload time"""
    try:
        if not os.path.exists(NEXT_RELOAD_FILE):
            next_time = datetime.now() + timedelta(minutes=5)
            write_next_reload_time(next_time)
            return next_time.isoformat()
            
        with open(NEXT_RELOAD_FILE, 'r') as f:
            return f.read().strip()
    except Exception as e:
        print(f"[Scheduler] ❌ Error reading next reload time: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/scheduler/trigger', methods=['POST'])
def trigger_scheduler():
    """Trigger the scheduler manually"""
    try:
        result = run_scheduler_job(source="manual")
        if result is None:
            return jsonify({'error': 'Scheduler run already in progress'}), 409
        if result:
            return jsonify({'message': 'Scheduler triggered successfully'}), 200
        return jsonify({'error': 'Failed to trigger scheduler'}), 500
    except Exception as e:
        print(f"[Scheduler] ❌ Error triggering scheduler: {e}")
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    print("🚀 Starting Enhanced Test Case Generator Scheduler...")
    
    # Initialize scheduler
    scheduler = BackgroundScheduler()
    scheduler.add_job(
        run_scheduler_job,
        trigger=IntervalTrigger(minutes=5),
        id="standalone_scheduler_job",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=120,
    )
    scheduler.start()
    
    print("✅ Scheduler started and running every 5 minutes")
    print(f"📁 Reload time file: {NEXT_RELOAD_FILE}")
    
    # Run Flask app
    app.run(port=5001)