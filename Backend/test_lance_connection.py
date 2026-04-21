#!/usr/bin/env python3
"""
Test script to check LanceDB connection and available tables
"""

import os
import sys
import lancedb

# Add the current directory to Python path
current_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, current_dir)

from app.config import Config

def main():
    print("🔍 Testing LanceDB Connection")
    print("=" * 50)
    
    print(f"LANCE_DB_PATH: {Config.LANCE_DB_PATH}")
    print(f"TABLE_NAME_LANCE: {Config.TABLE_NAME_LANCE}")
    
    try:
        # Connect to LanceDB
        print(f"\n📡 Connecting to LanceDB at: {Config.LANCE_DB_PATH}")
        db = lancedb.connect(Config.LANCE_DB_PATH)
        
        # List all tables
        print(f"\n📋 Available tables:")
        tables = db.table_names()
        for table in tables:
            print(f"  - {table}")
        
        # Try to open the specific table
        print(f"\n🔍 Trying to open table: {Config.TABLE_NAME_LANCE}")
        try:
            table = db.open_table(Config.TABLE_NAME_LANCE)
            print(f"✅ Successfully opened table: {Config.TABLE_NAME_LANCE}")
            
            # Get table info
            print(f"\n📊 Table info:")
            print(f"  Schema: {table.schema}")
            print(f"  Number of rows: {table.count_rows()}")
            
        except Exception as e:
            print(f"❌ Error opening table {Config.TABLE_NAME_LANCE}: {e}")
            
            # Try to list tables again to see if there's a naming issue
            print(f"\n🔍 Available tables again:")
            tables = db.table_names()
            for table in tables:
                print(f"  - {table}")
                
    except Exception as e:
        print(f"❌ Error connecting to LanceDB: {e}")

if __name__ == "__main__":
    main()

