Put the TLS certificate here as fullchain.pem and privkey.pem (chmod 600 privkey.pem).
For a quick UAT test only, a self-signed pair:
  openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=cc.local" -keyout privkey.pem -out fullchain.pem
Never commit real keys.
