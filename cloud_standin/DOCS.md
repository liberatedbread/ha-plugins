# Cloud Stand-In

Some devices still work but only talk to a vendor server that has been switched
off. This add-on answers DNS lookups for those servers with its own address, then
plays the part of the server. Readings appear in Home Assistant as MQTT entities.

**Untested on real hardware.** The formats come from the Liberated Bread protocol
specs, which are community research.

| Device | What you get | What it does not do |
| --- | --- | --- |
| Fitbit Aria (FB201) | Weight, time and scale battery | Aria 2 and Aria Air use a different protocol |
| Enel X JuiceBox | Voltage, current, energy, temperature, status | Never sends the charger anything |
| Sengled Wi-Fi bulbs | The two start-up replies a bulb needs to find your MQTT broker | No broker, no entities |
| Anything else | A DNS redirect to a server you run | |

## Before you start

- Give this machine a **fixed IP address**.
- Install the **MQTT integration** for the Aria and JuiceBox entities.
- Port 53 must be free. The AdGuard Home and Dnsmasq add-ons also use it. If you
  run one of those, turn `dns_enabled` off and add the redirects there instead.
- Ports 53, 123, 80 and the JuiceBox ports are opened on the host itself.
  Lookups from outside private address ranges are ignored, but do not forward
  these ports from your router.

## Pointing devices at it

Set only the affected device's DNS server to this machine: in the device's own
Wi-Fi setup if it has one, or with a per-device DHCP option in your router.

You can make it the DNS server for the whole network, but then `upstream_dns`
must be set (for example to your router), or every other name is refused. If this
machine is down, lookups fail for everything that uses it.

## Fitbit Aria (FB201)

1. Reserve an IP address for the scale in your router and put it in
   `aria_clients`. This is required: `www.fitbit.com` is a live website, so it is
   redirected only for the addresses listed.
2. Turn on `aria_enabled`. Port 80 must be free on this machine.
3. Optionally list `aria_users`. The scale chooses a user by weight, so the
   ranges should not overlap.
4. Turn on `ntp_enabled` if the scale shows the wrong time.

Weigh-ins that arrive while Home Assistant is restarting are kept and sent later.

## Enel X JuiceBox

Turn on `juicebox_enabled`. The charger's reporting names are redirected here and
the directory service is blocked, so the charger keeps its current settings.

This is read-only on purpose. The reply a charger expects also **sets its charging
current**, so this add-on never replies. Without a server the charger falls back to
its offline current limit; check that limit suits your circuit.

## Sengled Wi-Fi bulbs

These bulbs need re-provisioning with a tool such as SengledTools, pointed at this
machine. `sengled_enabled` then answers the bulb's two HTTP requests. You also need
an MQTT broker that accepts TLS 1.2 connections without a login, set with
`sengled_broker_host` and `sengled_broker_port`. Keep that broker separate from
your main one.

## Other redirects

```yaml
redirects:
  - host: example-vendor.com
    target: 192.168.1.20      # leave out for this machine, or "block"
    subdomains: true
    clients: 192.168.1.50     # leave out for every device
```

A redirect only helps devices that do not check the server's certificate. One that
does will refuse to connect.

## Troubleshooting

- `cannot listen on DNS port 53`: another add-on is using it.
- No entities: check that the MQTT integration is set up, then the add-on log.
- Turn on `debug_logging` to see each lookup.
