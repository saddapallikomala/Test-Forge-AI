import os
import sys

# Add the Backend directory to Python path
current_dir = os.path.dirname(os.path.abspath(__file__))
backend_dir = os.path.join(current_dir, 'Backend')
sys.path.append(backend_dir)

from app.config import Config
import psycopg2

try:
    # Get connection using the app's configuration
    conn = Config.get_postgres_connection()
    cur = conn.cursor()
    
    # Execute version query
    cur.execute('SELECT version();')
    version = cur.fetchone()[0]
    print("PostgreSQL Version:", version)
    
    # Also print the configuration being used
    print("\nConnection Details:")
    print(f"Database: {Config.POSTGRES_DB}")
    print(f"Host: {Config.POSTGRES_HOST}")
    print(f"Port: {Config.POSTGRES_PORT}")
    
    # Close connection
    cur.close()
    conn.close()
except Exception as e:
    print("Error connecting to database:", str(e)) 