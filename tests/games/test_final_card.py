import dataclasses
import io

import pytest
from PIL import Image

from vezina.games import final_card as fc
from vezina.games.card import INVITE_SIZE, SERVER_SIZE, Invite
from vezina.nhl.models import PlayByPlay, parse_goalies, parse_three_stars
from vezina.services.emojis import DEFAULT_LOGO_DIR


@pytest.fixture
def pbp(nhl_fixture):
    return PlayByPlay.from_api(nhl_fixture("pbp_final"))


@pytest.fixture
def box(nhl_fixture):
    return nhl_fixture("boxscore_final")


@pytest.fixture
def stars(nhl_fixture):
    return parse_three_stars(nhl_fixture("landing_final"))


def png_bytes(color=(200, 30, 30, 255), size=(60, 80)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, format="PNG")
    return out.getvalue()


def size(png: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(png)) as img:
        return img.size


def test_stars_carry_their_photo_else_the_team_logo(pbp, box, stars):
    photo = png_bytes()
    first = stars[0].player_id
    assert first is not None and stars[0].headshot.startswith("https://assets.nhle.com/")
    card = fc.final_card(pbp, stars, parse_goalies(box), box, {first: photo}, "", DEFAULT_LOGO_DIR)
    assert [s.name for s in card.stars] == ["A. Svechnikov", "S. Aho", "T. Hall"]
    assert card.stars[0].photo == photo and card.stars[0].stat == "2 G, 0 A"
    assert card.stars[1].photo is None and card.stars[1].logo == DEFAULT_LOGO_DIR / "CAR.png"


def test_status_names_the_winner_and_goalies_keep_the_summary_lines(pbp, box, stars):
    card = fc.final_card(pbp, stars, parse_goalies(box), box)
    assert card.winner == "CAR" and card.status == "CAR WIN · Final"
    assert card.goalies == (
        ("EDM", "D. Levi", "29/36", ".806", "7", "L"),
        ("CAR", "P. Kochetkov", "11/15", ".733", "4", "W"),
    )


def test_leaders_per_team_by_shots_and_blocks(box):
    groups = fc.skater_leaders(box, ("EDM", "CAR"))
    assert [g[0] for g in groups] == ["Shots on goal", "Blocked shots"]
    shots, blocks = groups
    assert shots[1][0] == ("L. Draisaitl", "4") and shots[2][0] == ("S. Walker", "5")
    assert blocks[1][0] == ("C. Murphy", "5") and blocks[2][0] == ("J. Slavin", "3")
    assert all(len(side) <= 3 for g in groups for side in g[1:])


def test_leaders_skip_zeroes_and_survive_a_malformed_boxscore():
    box = {
        "playerByGameStats": {
            "awayTeam": {"forwards": [{"name": {"default": "A"}, "sog": 0}, None]},
            "homeTeam": "nonsense",
        }
    }
    assert fc.skater_leaders(box, ("A", "B")) == (
        ("Shots on goal", (), ()),
        ("Blocked shots", (), ()),
    )
    assert fc.skater_leaders({}, ("A", "B"))[0] == ("Shots on goal", (), ())


def test_render_adds_the_underdog_banner_at_the_bottom(pbp, box, stars):
    card = fc.final_card(pbp, stars, parse_goalies(box), box, logos=DEFAULT_LOGO_DIR)
    width, plain = size(fc.render(card))
    assert width == fc.WIDTH + fc.BOX_WIDTH  # the box score's column beside the rest
    banner = dataclasses.replace(card, underdog="UNDERDOG WIN · CAR +163")
    png = fc.render(banner)
    _, tall = size(png)
    assert tall > plain
    with Image.open(io.BytesIO(png)) as img:
        bottom = img.convert("RGB").crop((0, tall - 150, width, tall))
        colours = [c for _, c in bottom.getcolors(maxcolors=1_000_000) or []]
        reds = [c for c in colours if isinstance(c, tuple) and c[0] > 200 and c[1] < 80 > c[2]]
        assert reds  # the banner's red


def test_render_survives_a_bad_photo_no_stars_and_a_shootout(pbp, box, stars, nhl_fixture):
    first = stars[0].player_id
    assert first is not None
    card = fc.final_card(pbp, stars, [], box, {first: b"not an image"})
    assert size(fc.render(card))[0] == fc.WIDTH + fc.BOX_WIDTH
    shootout = PlayByPlay.from_api(nhl_fixture("pbp_shootout"))
    bare = fc.final_card(shootout, [], [], {})
    assert bare.score.shootout and size(fc.render(bare))[0] == fc.WIDTH + fc.BOX_WIDTH
    assert size(fc.render(bare, fc.STACKED))[0] == fc.WIDTH


def test_alt_text(pbp, box, stars):
    card = fc.final_card(pbp, stars, [], box, underdog="UNDERDOG WIN · CAR +163")
    assert fc.alt_text(card) == (
        "CAR WIN · Final: EDM 4 - 7 CAR; three stars A. Svechnikov (CAR), S. Aho (CAR), "
        "T. Hall (CAR); UNDERDOG WIN · CAR +163"
    )


def test_scoring_lists_every_goal_with_its_assists(pbp, box, stars):
    card = fc.final_card(pbp, stars, [], box)
    goals = card.score.goals
    assert len(goals) == 11 and goals[0].when == "1st 10:38"
    assert (goals[0].scorer, goals[0].assists) == ("Owen Michaels (3)", "Ryan Shea, Devon Levi")
    assert goals[-1].score == "4 - 7"
    fewer = dataclasses.replace(card, score=dataclasses.replace(card.score, goals=goals[:1]))
    # stacked, the box score below the rest: each goal adds height
    assert size(fc.render(fewer, fc.STACKED))[1] < size(fc.render(card, fc.STACKED))[1]


def test_layouts_side_by_side_by_default_and_stacked_on_request(pbp, box, stars, monkeypatch):
    card = fc.final_card(pbp, stars, parse_goalies(box), box, logos=DEFAULT_LOGO_DIR)
    side_w, side_h = size(fc.render(card))
    stacked_w, stacked_h = size(fc.render(card, fc.STACKED))
    assert (side_w, stacked_w) == (fc.WIDTH + fc.BOX_WIDTH, fc.WIDTH)
    assert side_h < stacked_h  # the box score beside the rest, not below it
    monkeypatch.setattr(fc, "LAYOUT", fc.STACKED)  # reverting is one constant
    assert size(fc.render(card))[0] == fc.WIDTH


def test_boxscore_shows_team_logos(pbp, box, stars, monkeypatch):
    from vezina.games import score_image

    pasted: list[object] = []
    real = score_image.paste_logo
    monkeypatch.setattr(
        score_image, "paste_logo", lambda *a, **k: pasted.append(a[1]) or real(*a, **k)
    )
    card = fc.final_card(pbp, stars, [], box, logos=DEFAULT_LOGO_DIR)
    fc.render(card)
    # the header's two logos, then one per goal in the box score
    goals = [p for p in pasted[2:]]
    assert len(goals) == len(card.score.goals) == 11
    assert goals[0] == DEFAULT_LOGO_DIR / "EDM.png" and goals[-1] == DEFAULT_LOGO_DIR / "CAR.png"


def photos_for(stars) -> dict[int, bytes]:
    return {s.player_id: png_bytes() for s in stars if s.player_id is not None}


def test_missing_nothing_for_a_published_game(pbp, box, stars):
    assert fc.missing(pbp, stars, parse_goalies(box), box, photos_for(stars)) == ()


def test_missing_names_what_the_nhl_has_not_published(pbp, box, stars):
    goalies = parse_goalies(box)
    photos = photos_for(stars)
    live = dataclasses.replace(pbp, state="LIVE")
    assert fc.missing(live, stars, goalies, box, photos) == ("final state",)
    assert fc.missing(pbp, stars[:2], goalies, box, photos) == ("three stars",)
    assert fc.missing(pbp, stars, goalies, box, {}) == ("star photos",)
    undecided = [dataclasses.replace(g, decision=None) for g in goalies]
    assert fc.missing(pbp, stars, undecided, box, photos) == ("goalie decisions",)
    short = json_copy(box)
    short["playerByGameStats"]["homeTeam"]["forwards"][0]["goals"] = 0
    scorer = next(p for p in short["playerByGameStats"]["homeTeam"]["forwards"] if p.get("goals"))
    scorer["goals"] -= 1
    assert fc.missing(pbp, stars, goalies, short, photos) == ("boxscore goals",)
    assert "boxscore goals" in fc.missing(pbp, stars, goalies, {}, photos)


def json_copy(data):
    import json

    return json.loads(json.dumps(data))


def test_the_invite_sits_at_the_foot_of_the_boxscore_column(pbp, box, stars, monkeypatch):
    from vezina.games import card as card_mod

    drawn: list[tuple[str, int, float]] = []
    real = card_mod.centred

    def spy(draw, x, y, text, width, size, *a, **k):
        drawn.append((text, size, y))
        return real(draw, x, y, text, width, size, *a, **k)

    monkeypatch.setattr(card_mod, "centred", spy)
    link = "https://discord.gg/UWJE4Jwa6t"
    invite = Invite("Hockey Freaks", link)
    card = fc.final_card(pbp, stars, [], box, invite=invite)
    png = fc.render(card)
    invite_rows = [(t, s) for t, s, _ in drawn]
    assert invite_rows == [("Hockey Freaks", SERVER_SIZE), (link, INVITE_SIZE)]  # name on top
    assert INVITE_SIZE > SERVER_SIZE > 28  # large: bigger than the boxscore's rows
    # bottom-justified: the link's ink ends level with the main column's bottom,
    # well below the last goal (the left column is the taller one here)
    with Image.open(io.BytesIO(png)) as img:
        column = img.convert("RGB").crop((fc.WIDTH + 20, 0, img.width - 20, img.height))
    plain = fc.render(dataclasses.replace(card, invite=Invite()))
    with Image.open(io.BytesIO(plain)) as img:
        bare = img.convert("RGB").crop((fc.WIDTH + 20, 0, img.width - 20, img.height))
    assert column.size == bare.size  # the invite fits beside the taller main column
    from PIL import ImageChops

    box_ = ImageChops.difference(column, bare).getbbox()
    assert box_ is not None and column.height - box_[3] < 160  # near the foot of the body


def test_the_invite_in_the_stacked_layout_and_either_part_alone(pbp, box, stars):
    link = "https://discord.gg/UWJE4Jwa6t"
    card = fc.final_card(pbp, stars, [], box)
    _, plain = size(fc.render(card, fc.STACKED))
    _, with_invite = size(
        fc.render(dataclasses.replace(card, invite=Invite(link=link)), fc.STACKED)
    )
    assert with_invite > plain
    assert not Invite() and Invite(link=link) and Invite("Hockey Freaks")
