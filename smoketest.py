from google.cloud import bigquery

client = bigquery.Client()
query = "SELECT MAX(block_timestamp) FROM `bigquery-public-data.crypto_bitcoin.blocks`"
for row in client.query(query).result():
    print(row)  