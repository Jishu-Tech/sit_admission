
import subprocess

sql = """
CONNECT system/system@XE

CREATE TABLE STUDENT (
    ID NUMBER PRIMARY KEY,
    NAME VARCHAR2(100),
    EMAIL VARCHAR2(100)
);

INSERT INTO STUDENT VALUES (1, 'Jishu', 'jishu@gmail.com');

COMMIT;

SELECT * FROM STUDENT;

EXIT;
"""

result = subprocess.run(
    [
        r"C:\oraclexe\app\oracle\product\10.2.0\server\BIN\sqlplus.exe",
        "-S",
        "/nolog"
    ],
    input=sql,
    capture_output=True,
    text=True
)

print(result.stdout)
print(result.stderr)
