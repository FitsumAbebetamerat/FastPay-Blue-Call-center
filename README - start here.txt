FastPay Blue contact center
===========================

WINDOWS LAPTOP
  1. Unzip this package somewhere permanent, for example C:\FastPay Blue
  2. Double-click "Install FastPay Blue.bat" and allow administrator rights.
     First time: 40-60 minutes. Windows may restart once; set-up continues by itself after you sign in.
  3. Double-click "FastPay Blue" on the desktop. Keep its window open while you work; close it to stop.
     The browser opens http://localhost:8080
  4. Sign in as agent, supervisor, manager, compliance or admin with the demo password shown at the end of set-up.
     Allow the microphone. Dial 7000 from a staff phone to call in as a test customer.

UBUNTU SERVER (UAT / PRODUCTION)
  sudo ./installer/fastpay-blue.sh install --server --domain cc.yourdomain.com --cert fullchain.pem --key privkey.pem
  sudo fastpay-blue start
  sudo fastpay-blue admin <username> "<Full name>"

More: INSTALL.md (Option A). Problems on Windows: send %LOCALAPPDATA%\FastPayBlue\setup.log
