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
