SRK WARRIORS ODISHA - INTEGRATED FRONTEND + BACKEND

Files:
- Final_SRK.html : your frontend (renamed to the filename app.py expects)
- app.py         : Flask backend and /api/register endpoint
- requirements.txt
- .env.example   : optional email/admin configuration template

WINDOWS LOCAL SETUP
1. Install Python 3.10+.
2. Extract this folder.
3. Open Command Prompt or VS Code terminal in this folder.
4. Create a virtual environment:
      py -m venv .venv
5. Activate it:
      .venv\Scripts\activate
6. Install dependencies:
      pip install -r requirements.txt
7. Run:
      python app.py
8. Open this URL in your browser:
      http://127.0.0.1:8000

IMPORTANT
- Do not open Final_SRK.html directly by double-clicking it.
- Open the website through http://127.0.0.1:8000 so the relative
  /api/register request reaches the Flask backend on the same origin.
- The SQLite database is created automatically at data/registrations.db.
- Email notifications are optional. Configure real SMTP values using
  environment variables or a private .env file; never publish passwords.
- Set a strong ADMIN_TOKEN before using the admin API.
- For public production hosting, use persistent disk/storage for SQLite
  and configure environment variables and HTTPS.
