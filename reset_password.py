"""Forgot password: run on the main PC ->  python reset_password.py"""
from getpass import getpass
from app import q, generate_password_hash

user = input("Email or mobile: ").strip().lower()
shop = q("SELECT id FROM shops WHERE email=? OR mobile=?", user, user, one=True)
password = getpass("New password (8+): ") if shop else ""
if shop and len(password) >= 8:
    q("UPDATE shops SET password=? WHERE id=?", generate_password_hash(password), shop["id"])
    print("Password changed")
else:
    print("Account dorakaledu, leda password chinnadi")
