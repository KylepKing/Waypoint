from backend.names import name_score, normalize_name, spelling_score


def test_accents_and_punctuation_fold_away() -> None:
    assert normalize_name("The Café du Monde") == "cafe du monde"
    assert normalize_name("Robert's Bar & Liquor") == "roberts bar and liquor"
    assert normalize_name("Lafayette Cemetery #1") == "lafayette cemetery number 1"
    assert normalize_name("Đông Phương") == normalize_name("Dong Phuong")


def test_other_scripts_are_kept_not_erased() -> None:
    assert normalize_name("東京タワー") == "東京タワー"
    assert normalize_name("Ακρόπολη") == "ακροπολη"
    assert spelling_score("東京タワー", "東京タワー") == 100
    assert spelling_score("東京タワー", "浅草寺") < 50


def test_scores() -> None:
    assert name_score("Napoleon House", "Napoleon House Bar") == 100
    assert name_score("Bar", "Bar Tonique") < 85
    assert spelling_score("Musée d'Orsay", "Musee d Orsay") == 100


def test_a_shared_prefix_does_not_carry_a_different_name() -> None:
    assert name_score("New Orleans Mint", "New Orleans Inn") < 85
    assert spelling_score("Lafayette Cemetery #1", "Lafayette Cemetery #2") < 85
    assert name_score("Grand Hotel Paris", "Grand Hotel Pariser") >= 85  # a slip, not a new word
    assert name_score("W New Orleans French Quarter", "Wyndham New Orleans French Quarter") < 85
    assert name_score("Sukho Thai", "SukhoThai") >= 85  # spacing only


def test_spelling_variants_still_match() -> None:
    for a, b in [
        ("Orpheum Theatre", "Orpheum Theater"),
        ("Vaughan's Lounge", "Vaughn's Lounge"),
        ("La Petit Grocery", "La Petite Grocery"),
        ("Mahony's Po-Boy Shop", "Mahoney's Po-boy Shop"),
    ]:
        assert spelling_score(a, b) >= 90, (a, b)
