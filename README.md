# Print queue

From sold on Shopify or eBay to printed on a Bambu Lab P3C, on one page.

Print queue is a small self-hosted app for a one-person 3D printing shop. It collects the orders, knows which 3MF file and colour each one needs, has Bambu Studio slice them on your server, and starts the printer. A Discord bot does the same from your phone.

[![The queue page, with prints grouped by the day they have to be sent](docs/queue.png)](print-queue-demo.mp4)

**[Watch the demo video](print-queue-demo.mp4)** (3 minutes, no sound). Its orders, customers and costs are made up and the printer's answers are simulated. The camera picture is real.

## What it does

- **Queue:** open orders grouped by the day they have to be sent, with the print time and filament of each. Tick several prints of one colour to put them on one plate.
- **Print:** look at a fresh photo of the bed and click once. The server slices the plate in the right colour and starts the printer. You can also open the plate in Bambu Studio first.
- **Printer:** live camera, progress, temperatures, fans, speed, movement, loaded rolls, and skipping one part of a plate.
- **Orders:** a photo of the finished print, printing again, and the profit after fees, shipping label, filament, power and failed prints.
- **Sending:** "Buy label" opens the order in Shopify, and "Mark as sent" passes it on to Shopify.
- **Stock, Filament and Models:** parts on the shelf, the grams left on each roll, and which file belongs to which SKU, with a tab for each folder.
- **Statistics:** best sellers, profit per product, and why prints fail.
- **Plates and parts:** choose what to print of a file, for example one part that failed, or the plates of a 3MF one by one, each in its own colour.
- **One-offs:** send any 3MF project to the bot with `/print`. It goes on the queue, and stays available on the Models page, in its own tab.
- **Discord bot:** new orders, bed photos, a Print button, printer problems with the buttons to answer them, and finished prints.

![The printer page, with the live camera and the controls](docs/printer.png)

eBay orders come in through Shopify, so eBay has to be connected to your Shopify store. The app does not talk to eBay itself.

## What you need

- A Bambu Lab P3C with **LAN Only** and **Developer Mode** switched on. Other printers are not supported.
- A Shopify store, and an app for it from the Shopify Dev Dashboard.
- Your models as 3MF projects, saved in Bambu Studio.
- A server with Docker, or a Windows PC with Python and Bambu Studio.
- Optional: a Discord bot.

## Set it up on a server

1. Copy the example files, and leave out `.example` in the new names:

   ```sh
   cp config.example.json config.json
   cp models.example.csv models.csv
   cp base.example.3mf base.3mf
   cp compose.example.yaml compose.yaml
   ```

2. Fill in `config.json` (see below), and change the lines marked `CHANGE` in `compose.yaml`.
3. Start it:

   ```sh
   docker compose up -d --build
   ```

4. Open `http://your-server:8765`. On the **Models** page, link each SKU to its 3MF file. **Check store** lists the products that have no model yet.
5. Enter your costs and fees under **Settings**. The profit figures need them.

Changes to `config.json` need a restart: `docker restart print-queue`.

### On a Windows PC instead

Copy `config.json`, `models.csv` and `base.3mf` as above. In `config.json`, remove `slicer` and `studio`, add `"bambu_studio"` with the full path of `bambu-studio.exe`, and set `models_folder` to your own folder. Write paths with `/`. Then:

```sh
py -m pip install discord.py==2.7.1 paho-mqtt==2.2.0
py app.py
```

The camera also needs `ffmpeg` on the PATH.

## config.json

| Setting | What it is |
|---|---|
| `store` | The part of your store address before `.myshopify.com` |
| `client_id`, `client_secret` | From your app in the Shopify Dev Dashboard |
| `models_folder` | The folder with your 3MF files. `/models` in Docker |
| `slicer` | Address of the helper in the Bambu Studio container |
| `studio` | Address of the Bambu Studio desktop, for the links on the page |
| `timezone` | The time zone of your shop |
| `hosts` | Optional list of full domain names that you open the page with |
| `printer` | Its `address`, `serial` and `access_code`, from the printer's screen. Without an access code, the printer is left out |
| `discord` | The bot's `token`, and the `channel` number. Without a channel, it sends you private messages. Without a token, there is no bot |
| `short_names` | Shorter names for long product titles |
| `colours` | Each colour you sell: its filament slot in `base.3mf`, and its hex colour |

**Shopify permissions:** `read_orders` and `read_products`. Shopify's ship-by dates and "Mark as sent" also need `read_merchant_managed_fulfillment_orders` and `write_merchant_managed_fulfillment_orders`.

**Discord permissions in the channel:** View Channel, Send Messages, Embed Links and Attach Files. Only the owner of the Discord application can use the bot's buttons and commands.

**One-off files** are saved in the folder `One-offs` in the models folder, so the app needs to be able to write there. Discord sets the size limit of a file: 20 MB without Nitro. Put a bigger file in that folder yourself and add it on the Models page. Before you add a print, the app shows the profile that it will be sliced with.

**SKUs:** end a SKU with its colour, such as `CONTROLLER_STAND_black`. `models.csv` lists it once, without the colour. A colour in the variant title wins over the one in the SKU.

**base.3mf** holds the printer, print preset and filaments for single-colour prints. To use your own, save any project with the filaments you want from Bambu Studio under that name. Models with more than one colour keep the settings of their own file if that is for the same printer. If not, they get the printer and preset of `base.3mf` and keep their own colours. That needs a file with the same types of filament as `base.3mf`, in the same order, and no more of them.

## Security

**The page has no login.** Anyone who can open it can see your orders and control your printer. Keep it inside your home network or behind a VPN, and never forward its port to the internet.

`config.json` holds the keys to your shop, printer and bot. `.gitignore` leaves out every file that it does not list by name, so your keys, orders, photos and models are not committed.

Access to Docker is as good as full access to the server. Only the small `power.py` service has it, for the buttons that start and stop Bambu Studio. You can remove that service.

## How it is built

Python's standard library and plain JavaScript, with a SQLite database. The only packages are `discord.py` and `paho-mqtt`.

| File | What it does |
|---|---|
| `app.py` | Web server, Shopify, queue, stock, costs and statistics |
| `bambu.py` | Reads, recolours and combines 3MF projects |
| `slicer/slicer.py` | Runs Bambu Studio, inside its container or on a PC |
| `printer.py` | Talks to the printer: state, camera, files and controls |
| `bot.py` | The Discord bot |
| `power.py` | Starts and stops the Bambu Studio container |
| `picture.py` | Draws a picture of a plate |
| `index.html`, `page.js`, `page.css` | The page |
| `alerts.json`, `filaments.json` | Bambu Lab's error texts and filament colours |

`test_app.py` and `test_bot.py` use the real models of the shop that this was made for, which are not included. They show how the app should behave, but do not run without changes.

## Good to know

- It was made for one shop with one printer, so expect to adapt it.
- Starting a print moves a real machine. Check the bed photo every time.
- This is not a product of Bambu Lab, Shopify, eBay or Discord. The texts in `alerts.json` and the certificates in `bambu-ca.pem` are Bambu Lab's.
