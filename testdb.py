import oracledb
import config

try:
    conn = oracledb.connect(
        user=config.DB_USER,
        password=config.DB_PASSWORD,
        host=config.DB_HOST,
        port=config.DB_PORT,
        service_name=config.DB_SERVICE
    )

    print("Oracle Database Connected Successfully!")

    conn.close()

except Exception as e:
    print("Database Connection Failed!")
    print(e)