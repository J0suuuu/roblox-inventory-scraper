# Roblox Inventory Scraper

A Windows desktop app for browsing and comparing Roblox inventories by account ID or username.

- Filter items by category, availability, Limited status, or price.
- Sort public inventory items by acquisition date when Roblox provides one.
- Compare Roblox-created items across two accounts and see each filtered inventory's value.
- Cache inventory data, thumbnails, and observed prices locally. For restricted accounts, record items worn on their public avatar.

## Run locally

Install Python 3.10 or later with Tkinter. Double-click `Abrir.cmd` or run `python app.py` from the project directory. No additional Python packages are needed.

The app keeps its user list, SQLite cache, and logs in `%LOCALAPPDATA%\RobloxInv`. Inventory coverage and estimated historical prices depend on the data available from the source.
