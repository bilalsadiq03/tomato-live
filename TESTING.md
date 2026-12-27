# Tomato Live: from-scratch test run

This guide starts all dependencies, creates isolated actors, walks one order through a signed payment and rider assignment, and checks the SSE and support endpoints. It uses PowerShell and the local Compose deployment.

## 1. Clean startup

In the repository root:

```powershell
Copy-Item .env.example .env
```

Edit `.env` and set a unique `JWT_SECRET`. Leave `PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test` and `ENABLE_EVAL_ENDPOINTS=true` for this test. Start Docker Desktop, then run:

```powershell
docker compose up --build -d
docker compose ps
```

Wait until `postgres`, `redis`, `api` and `worker` show healthy/running. Check the API:

```powershell
Invoke-RestMethod http://localhost:8000/api/health
```

Expected: `status` is `healthy`. Open `http://localhost:8000/docs` and confirm the routes are present. The API container applies migrations before startup; inspect `docker compose logs api` if it does not become healthy.

To start with empty local data, run `docker compose down -v` before `up`. This deletes the Compose database and Redis volumes.

## 2. Seed actors and place a paid order

Create one rider, restaurant and customer close together. The hook returns bearer tokens and IDs:

```powershell
$actors = Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/eval/actors -ContentType 'application/json' -Body '{"riders":1,"restaurants":1,"customers":2,"near":{"lat":12.9716,"lng":77.5946},"rider_capacity":2}'
$rider = $actors.riders[0]
$restaurant = $actors.restaurants[0]
$customer = $actors.customers[0]
$otherCustomer = $actors.customers[1]
$riderHeaders = @{ Authorization = "Bearer $($rider.token)" }
$restaurantHeaders = @{ Authorization = "Bearer $($restaurant.token)" }
$customerHeaders = @{ Authorization = "Bearer $($customer.token)" }
```

Create the order. Keep the returned order ID and total:

```powershell
$key = [guid]::NewGuid().ToString()
$body = @{ restaurant_id = $restaurant.id; items = @(@{ name = 'Test meal'; quantity = 2; unit_price = 125.50 }) } | ConvertTo-Json -Depth 5
$order = Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/orders -Headers ($customerHeaders + @{ 'Idempotency-Key' = $key }) -ContentType 'application/json' -Body $body
$order | ConvertTo-Json -Depth 5
```

Expected: `status` is `PLACED`, `payment_status` is `PENDING`, and `total` is `251.00`. Repeat that request with the same key and same body; it must return the same order ID. Change the item price while reusing the key; the API must return HTTP 409.

## 3. Sign and send the payment webhook

The webhook amount is in minor currency units (paise), so the test total `251.00` is `25100`. This script signs the exact UTF-8 body bytes and sends the required `X-Signature` header:

```powershell
$event = @{ id = "evt-$([guid]::NewGuid())"; type = 'payment.succeeded'; data = @{ order_id = $order.id; amount = 25100 } } | ConvertTo-Json -Compress -Depth 5
$timestamp = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds().ToString()
$signedText = $timestamp + '.' + $event
$hmac = [System.Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes('whsec_aiopen_r2_test'))
$signature = [BitConverter]::ToString($hmac.ComputeHash([Text.Encoding]::UTF8.GetBytes($signedText))).Replace('-', '').ToLowerInvariant()
$sigHeader = "t=$timestamp,v1=$signature"
$payment = Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/payments/webhook -Headers @{ 'X-Signature' = $sigHeader } -ContentType 'application/json' -Body $event
$payment | ConvertTo-Json
```

Expected: `received` is `true`, and `payment_status` is `PAID`. Send the same event and signature again; it should return `duplicate: true`. Change one body byte without recomputing the signature; expect HTTP 401. A freshly signed event with an incorrect amount must be rejected with HTTP 409.

## 4. Accept and ready the order, then dispatch

The restaurant accepts the paid order, then marks it READY. The second transition puts the order onto Redis for the background worker:

```powershell
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/orders/$($order.id)/status" -Headers $restaurantHeaders -ContentType 'application/json' -Body '{"status":"ACCEPTED"}'
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/orders/$($order.id)/status" -Headers $restaurantHeaders -ContentType 'application/json' -Body '{"status":"READY"}'
```

Rider pings refresh online status and Redis GEO coordinates:

```powershell
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/riders/$($rider.id)/location" -Headers $riderHeaders -ContentType 'application/json' -Body '{"lat":12.9716,"lng":77.5946}'
Start-Sleep -Seconds 2
$offers = Invoke-RestMethod -Method Get -Uri "http://localhost:8000/api/riders/$($rider.id)/offers" -Headers $riderHeaders
$offers | ConvertTo-Json -Depth 5
```

Expected: an offer contains this order ID. If no offer appears, check `docker compose logs worker`, confirm the rider ping succeeded, and retry the offers GET after a few seconds. The worker sends the closest eligible rider one offer with a 30-second deadline.

Accept the offer and confirm the assignment:

```powershell
$offerId = $offers.offers[0].offer_id
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/api/riders/$($rider.id)/offers/$offerId/accept" -Headers $riderHeaders
Invoke-RestMethod -Method Get -Uri "http://localhost:8000/api/orders/$($order.id)" -Headers $customerHeaders | ConvertTo-Json -Depth 5
```

Expected: acceptance succeeds and the order response includes the rider assignment. Attempts to accept a second offer for the same order must fail; a rider at capacity must not be assigned another active order. An offer accepted after 30 seconds must fail even if expiry polling has not run yet.

## 5. Verify tracking and support

In a second PowerShell window, open an SSE stream (Ctrl+C to stop):

```powershell
curl.exe -N -H "Authorization: Bearer $($customer.token)" "http://localhost:8000/api/orders/$($order.id)/track"
```

Expected: an initial `snapshot` and subsequent `update` events. In the first window, send another rider location ping with changed coordinates; the stream should emit a location update and ETA.

Ask grounded support questions:

```powershell
Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/support/ask -Headers $customerHeaders -ContentType 'application/json' -Body (@{ order_id = $order.id; question = 'Where is my order?' } | ConvertTo-Json)
Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/support/ask -Headers $customerHeaders -ContentType 'application/json' -Body (@{ order_id = $order.id; question = 'Why is my order late?' } | ConvertTo-Json)
```

Expected: answers use the persisted order status and latest rider ping; the late question returns a category that is stored on the order. `$otherCustomer.token` must receive HTTP 403 when reading/tracking this order.

## 6. State-machine and role checks

- Try `DELIVERED` directly from `READY`: expect HTTP 409.
- Try `ACCEPTED` before payment on a newly created order: expect HTTP 409.
- Try updating another restaurant's order using the seeded restaurant token: expect HTTP 403.
- Rider location writes must use that rider's JWT and rider ID; mismatched IDs or another role get HTTP 403.
- Stop sending rider pings for more than 60 seconds. The rider is offline and must not receive a new offer.

Errors use a consistent object shape: `{"error":{"code":"...","message":"..."}}` (validation errors also include `details`).

## 7. Useful diagnostics

```powershell
docker compose logs -f api
docker compose logs -f worker
docker compose logs postgres redis
docker compose down
```

The `down` command retains named volumes. `down -v` removes them and resets local test data.
