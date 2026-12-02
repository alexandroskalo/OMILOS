# Gloam

*A LAN game of light, greed and nerve for 2–4 players. Built on [lanplay](README.md) and pygame.*

The arena is dark. Embers are scattered through the gloom, and each player has a hearth in one corner. Grab embers, carry them home, and bank them. The most banked embers after 100 seconds wins.

## The twist: light is a trade-off

Every ember you carry makes your lantern burn brighter, so you see farther. It also makes you visible to everyone else from farther away, and the load slows you down. A greedy run with a big haul lights you up like a beacon. A cautious run with a few embers keeps you hidden but earns little.

## How a match plays out

- **See and be seen.** Two players see each other inside the larger of their two lights, as long as no wall is in the way. Outside that range you don't know where your rivals are.
- **Tackle.** Dash into a glowing rival to knock half of what they carry onto the floor and stun them for about a second. The dropped embers are up for grabs, so the tackler can scoop them up. After a tackle the victim is briefly protected, and if two players dash into each other they just bounce apart.
- **Banking.** Standing on your hearth banks one ember at a time. While you bank, you are visible to everyone on the map, so a big deposit is a risk.
- **Bright embers.** Every 16 seconds a bright ember worth 3 appears near the centre and shines from far away. Everyone gets a banner when it appears, and the race is on.
- **Fair maps.** Each match builds a new arena from a shared seed. The layout is mirrored on both axes, so no corner has an advantage.

## Controls

| Key | Action |
|---|---|
| WASD / arrow keys | Move |
| Space or Shift | Dash (tackle) |
| Enter | Start the match (host, in the lobby) |
| Esc | Leave |

In the menu: type your name, **Tab** switches between the name and IP boxes, **F1** hosts a game, **Enter** in the IP box joins, **F5** searches the network again.

## Running it

```
pip install pygame
python gloam.py                        # menu: type your name, F1 to host, or an IP + Enter to join
python gloam.py --host --name Ann      # host straight away
python gloam.py --join 192.168.1.20    # join straight away
```

`gloam.py` must sit in the same folder as `lanplay.py`. The host needs to allow Python through the firewall (TCP 50007, UDP 50008). See the lanplay README for troubleshooting.

## Files

```
gloam.py        the game
test_gloam.py   headless tests (optional): python test_gloam.py
lanplay.py      the networking library (not part of this game)
```

## How it works

- **Host-authoritative.** One computer runs the real game; the others only send their inputs (about 60 times a second). The host sends state back about 40 times a second, and clients smooth it so movement looks fluid.
- **Fog of war on the server.** The host builds a different snapshot for every player and sends it with `net.send(snapshot, to=peer)`. Players you cannot see are never sent to you, so the darkness can't be cheated by reading network packets.
- **Shared random seed.** The host sends one seed and every machine builds the identical map from it, so the map is never sent over the network. The map generator uses its own tiny random number generator so different Python versions agree on the result.
- **Code layout.** All game rules live in `World` (no pygame, no sockets). `HostGame` and `ClientGame` connect it to lanplay, and `Renderer` is the only code that touches pygame. That split is what makes the rules testable without a window.

## Tests

`python test_gloam.py` runs 36 checks in about 20 seconds and needs no window: the rules, map determinism, per-player visibility, the network messages, a full 4-player match played by bots, and (if `lanplay.py` is next to it) a short match over real sockets.
