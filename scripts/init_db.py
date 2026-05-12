
import pymysql
import sys

def init_db():
    host = '127.0.0.1'
    user = 'root'
    password = '123456'
    db_name = 'db_zj'

    print(f"Connecting to MySQL at {host}...")
    try:
        # Connect without DB first to create it
        connection = pymysql.connect(
            host=host,
            user=user,
            password=password,
            charset='utf8mb4',
            cursorclass=pymysql.cursors.DictCursor
        )
        
        try:
            with connection.cursor() as cursor:
                # Create database if not exists
                print(f"Checking database '{db_name}'...")
                cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{db_name}` DEFAULT CHARACTER SET utf8mb4")
                print(f"Database '{db_name}' ensured.")
                
                # Switch to database
                connection.select_db(db_name)
                print(f"Successfully connected to database '{db_name}'.")
                
        finally:
            connection.close()
            
    except Exception as e:
        print(f"Error connecting to database: {e}")
        sys.exit(1)

if __name__ == "__main__":
    init_db()
