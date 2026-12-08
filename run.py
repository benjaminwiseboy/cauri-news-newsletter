"""Orchestrateur du pipeline : scrape → fraîcheur → anti-répétition → qualify →
select → write → publication de DEUX brouillons Ghost (brut + formaté).

Chaque étape persiste son artefact dans out/<date>/ pour inspection et debug.
La mémoire anti-répétition (history.json) est mise à jour en fin de run réussi.

Usage :
  python run.py                 # pipeline complet + publication des 2 brouillons
  python run.py --no-publish    # tout sauf la publication Ghost
  python run.py --date 2026-07-20
"""
from __future__ import annotations

import argparse
import sys
from datetime import date

import config
from agents import digest, images, publish, qualify, scrape, select, write
from agents.curate import History, TopicsMemory, filter_fresh


def _save(day_dir, name: str, content: str) -> None:
    day_dir.mkdir(parents=True, exist_ok=True)
    (day_dir / name).write_text(content, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=date.today().isoformat())
    parser.add_argument("--no-publish", action="store_true")
    parser.add_argument("--hybrid-body", action="store_true",
                         help="Publie le corps du numéro final en blocs Ghost natifs "
                              "(éditables) ; header/footer restent en carte HTML.")
    parser.add_argument("--test", action="store_true",
                         help="Slug/titre préfixés [TEST], et la mémoire anti-répétition "
                              "(history.json/topics.json) n'est PAS mise à jour.")
    parser.add_argument("--force", action="store_true",
                         help="Régénère même si l'édition existe déjà sur Ghost "
                              "(écrase le brouillon existant).")
    args = parser.parse_args()

    day = args.date
    day_dir = config.OUT_DIR / day
    print(f"=== Newsletter BRVM — édition {day} ===")

    # 0. Anti-doublon : deux déclencheurs (cron-job.org + cron GitHub de secours) peuvent
    # lancer la même édition. Si elle est déjà sur Ghost, on s'arrête AVANT tout appel LLM
    # (pas de tokens dépensés, et le brouillon — éventuellement retouché — n'est pas écrasé).
    if not (args.no_publish or args.test or args.force):
        if publish.edition_exists(f"cauri-news-{day}"):
            print(f"[run] l'édition {day} existe déjà sur Ghost — rien à faire "
                  f"(--force pour régénérer).")
            return 0

    # 1. Scrape (hors LLM)
    scraped = scrape.run(day)

    # 1b/1c. Fraîcheur (fenêtre [J-lookback, J[) puis anti-répétition (déjà servi dans un
    # numéro précédent). Si la matière est trop maigre (run déclenché très tôt, jour creux),
    # on élargit la fenêtre d'un jour, jusqu'à MAX_EXTRA_LOOKBACK_DAYS, plutôt que de
    # rédiger un numéro à rubriques vides — ça ne coûte aucun token (avant tout appel LLM).
    history = History.load()
    all_items = scraped.items
    for extra in range(config.MAX_EXTRA_LOOKBACK_DAYS + 1):
        scraped.items = history.filter_unseen(filter_fresh(all_items, day, extra_days=extra), day)
        if len(scraped.items) >= config.MIN_FRESH_ITEMS or extra == config.MAX_EXTRA_LOOKBACK_DAYS:
            break
        print(f"[freshness] seulement {len(scraped.items)} actus inédites "
              f"(< {config.MIN_FRESH_ITEMS}) — fenêtre élargie d'un jour")
    avoid_recent_topics = history.recent_titles(day)
    _save(day_dir, "01_scrape.json", scraped.model_dump_json(indent=2))

    if not scraped.items:
        print("[run] aucune actu fraîche et inédite — pas de numéro à générer.")
        # On n'écrit pas dans l'historique, rien n'a été consommé.
        return 0

    # Mémoire éditoriale : notions/chiffres déjà publiés, à ne pas répéter.
    topics = TopicsMemory.load()
    avoid_lecons = topics.recent("lecon", exclude_date=day)
    avoid_chiffres = topics.recent("sack_chiffre", exclude_date=day)
    avoid_funfacts = topics.recent("sack_funfact", exclude_date=day)

    # 2. Qualifie
    qualified = qualify.run(scraped)
    _save(day_dir, "02_qualified.json", qualified.model_dump_json(indent=2))

    # 3. Sélectionne 5 candidats/section (leçons déjà données exclues)
    selection = select.run(scraped, qualified, avoid_lecons=avoid_lecons,
                           avoid_recent_topics=avoid_recent_topics)
    _save(day_dir, "03_selection.json", selection.model_dump_json(indent=2))

    # 3b. Garde avant rédaction : sans aucun candidat "Hot news", le rédacteur reçoit une
    # commande impossible et renvoie souvent autre chose qu'un numéro (cause de l'échec du
    # 2026-12-08). On s'arrête ici, sans dépenser l'appel de rédaction (~0,15 $).
    filled = {s.section for s in selection.sections if s.candidats}
    empty = [s for s in ("hot_news", "la_lecon", "sur_le_continent", "sack_afrique", "le_radar")
             if s not in filled]
    if empty:
        print(f"[select] ATTENTION : rubrique(s) sans candidat : {', '.join(empty)}")
    if "hot_news" not in filled:
        raise SystemExit("❌ Aucun candidat pour 'Hot news' même après élargissement de la "
                         "fenêtre — rédaction annulée (aucun token dépensé pour la rédaction).")

    # 4a. Brouillon BRUT (draft 1) : infos candidates + score, non formatées — déterministe.
    digest_html = digest.build_digest_html(selection, scraped.items, day)
    _save(day_dir, f"digest-brut-{day}.html", digest_html)

    # 4b. Rédige la version formatée (draft 2)
    written = write.run(scraped, selection,
                        avoid_lecons=avoid_lecons, avoid_chiffres=avoid_chiffres,
                        avoid_funfacts=avoid_funfacts)

    # 4c. Illustration automatique (sans LLM) : image sous Hot news / Sur le continent /
    # Sack d'Afrique + image principale. Sans publication, on n'envoie rien sur Ghost
    # (les images gardent leur URL d'origine, pour l'aperçu local).
    written = images.illustrate(written, scraped, upload=not args.no_publish,
                                avoid_unsplash=topics.recent("unsplash", limit=1000))
    _save(day_dir, f"newsletter-brvm-{day}.html", written.html)

    # 5. Publie les DEUX brouillons sur Ghost
    title_final = f"[TEST] {written.title}" if args.test else written.title
    slug_brut = f"cauri-news-test-{day}-brut" if args.test else f"cauri-news-{day}-brut"
    slug_final = f"cauri-news-test-{day}" if args.test else f"cauri-news-{day}"
    title_brut = f"[TEST][BRUT] Cauri News — {day}" if args.test else f"[BRUT] Cauri News — {day}"

    if args.no_publish:
        print("[run] --no-publish : étape Ghost ignorée.")
    else:
        if args.hybrid_body:
            url_brut = publish.publish_fragment_native(title_brut, slug_brut, digest_html, "draft")
        else:
            url_brut = publish.publish_post(
                title_brut, slug_brut, digest_html, "draft", is_full_document=False,
            )
        publish_final = publish.publish_post_hybrid if args.hybrid_body else publish.publish_post
        final_kwargs = {} if args.hybrid_body else {"is_full_document": True}
        url_final = publish_final(
            title_final, slug_final, written.html, config.PUBLISH_STATUS,
            email_subject=written.subject, custom_excerpt=written.preview,
            feature_image=written.feature_image, feature_image_alt=written.feature_image_alt,
            feature_image_caption=written.feature_image_caption, **final_kwargs,
        )
        _save(day_dir, "05_publish.txt", f"brut : {url_brut}\nformaté : {url_final}\n")

    if args.test:
        print("[run] --test : mémoire anti-répétition (history.json/topics.json) NON mise à jour.")
        print(f"=== Terminé (test). Artefacts : {day_dir} ===")
        return 0

    # 6. Mémorise les infos consommées (candidats du numéro) pour ne pas les répéter.
    used_ids = {c.source_id for s in selection.sections for c in s.candidats if c.source_id}
    used_items = [it for it in scraped.items if it.id in used_ids]
    history.record(used_items, day)
    history.prune(day)
    history.save()
    print(f"[run] historique mis à jour (+{len(used_items)} infos, total {len(history.records)})")

    # 6b. Mémorise les notions/chiffres réellement publiés (leçon, Sack) — anti-répétition éditoriale.
    topics.record("lecon", written.lecon, day)
    topics.record("sack_chiffre", written.sack_chiffre, day)
    topics.record("sack_funfact", written.sack_funfact, day)
    for photo_id in written.unsplash_ids:   # pas deux fois la même photo Unsplash
        topics.record("unsplash", photo_id, day)
    topics.prune(day)
    topics.save()
    print(f"[run] mémoire éditoriale : leçon={written.lecon!r}, chiffre={written.sack_chiffre!r}")

    print(f"=== Terminé. Artefacts : {day_dir} ===")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 — échec propre + code non-zéro pour le CI
        print(f"❌ ÉCHEC pipeline : {e}", file=sys.stderr)
        sys.exit(1)
