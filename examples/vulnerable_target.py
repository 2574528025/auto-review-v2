import os
import sqlite3

BASE_DIR = "/var/app/uploads"


def find_user(db_path, name):
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT id, name FROM users WHERE name = '" + name + "'")
    rows = cur.fetchall()
    conn.close()
    return rows


def ping_host(host):
    os.system("ping -c 1 " + host)


def read_upload(user_path):
    full = os.path.join(BASE_DIR, user_path)
    return open(full, "r", encoding="utf-8").read()


def calc_total(price, qty):
    return round(price * qty * 1.08 + 0.1, 2)
