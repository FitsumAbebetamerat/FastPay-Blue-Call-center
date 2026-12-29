import os

# the server certificate check reads /etc/fastpay-blue/tls; tests that need it point CC_TLS_CERT elsewhere
os.environ["CC_TLS_CERT"] = "/nonexistent/fullchain.pem"
