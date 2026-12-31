"""COMPTEUR DE JETONS ET DE COÛT de chaque run (aucun appel en plus ; rien ne change au fonctionnement).

Chaque réponse d'IA passée par `requests` (Groq, Cerebras, NVIDIA, Cohere, OVHcloud, OpenRouter, Cloudflare, Gemini REST…) est
comptée automatiquement ; les appels Gemini faits avec la bibliothèque google-genai sont notés par `noter()`.
À la fin : tableau dans le résumé du run (coût réel ; coût si tout passait par Gemini payant) + JSON si COUT_IA_JSON est défini
(conservé 90 jours dans les « artifacts » du run, lu par le tableau de bord YouTube : coûts de production vs revenus)."""
import atexit
import json
import os
import sys
import threading
from datetime import datetime, timedelta, timezone

# tarifs Gemini payants, $ par million de jetons (ai.google.dev/gemini-api/docs/pricing, 04/12/2026) — sortie = réflexion comprise
TARIFS = {"gemini-3.5-flash": (1.5, 9.0), "gemini-3-flash": (0.5, 3.0), "gemini-3.1-flash-lite": (0.25, 1.5),
          "gemini-2.5-flash-lite": (0.1, 0.4), "gemini-2.5-flash": (0.3, 2.5),
          # 25/12/2026 : modèles réellement facturés (relevé Google) — absents avant, ils étaient comptés au tarif 3.5 Flash
          # (9 $ en sortie au lieu de 3,75 $) → coût surestimé. 3.6/3.7/3.8 Flash : 0,75 $ / 3,75 $ (vérifié sur la facture)
          "gemini-3.6-flash": (0.75, 3.75), "gemini-3.7-flash": (0.75, 3.75), "gemini-3.8-flash": (0.75, 3.75),
          "gemini-3.5-flash-lite": (0.3, 2.5), "gemini-3-pro-image": (2.0, 120.0), "gemini-3.1-flash-image": (0.5, 60.0),
          "gemini-2.5-flash-image": (0.3, 30.0),
          # voix (sortie = audio, 25 jetons / s)
          "gemini-3.8-flash-tts": (0.5, 9.0), "gemini-3.8-flash-lite-tts": (0.5, 6.0)}
# Fin des prix de lancement (page des prix Google, relevée le 31/12/2026) : ces modèles DOUBLENT le 1er janvier 2027, tout seuls ici aussi.
# Un run garde le prix du jour où il a tourné (le tableau de bord additionne les coûts enregistrés : décembre n'est pas recalculé).
HAUSSES = [("2027-01-01", {"gemini-3.6-flash": (1.5, 7.5), "gemini-3.7-flash": (1.5, 7.5), "gemini-3.8-flash": (1.5, 7.5),
                           "gemini-3.8-flash-tts": (1.0, 18.0), "gemini-3.8-flash-lite-tts": (1.0, 12.0)})]


def tarifs(jour=None):
    """Tarifs en vigueur au jour donné (« 2027-01-01 ») ; par défaut aujourd'hui, à l'heure de facturation de Google (Pacifique)."""
    jour = jour or (datetime.now(timezone.utc) - timedelta(hours=8)).strftime("%Y-%m-%d")
    t = dict(TARIFS)
    for debut, prix in HAUSSES:
        if jour >= debut:
            t.update(prix)
    return t


RECHERCHE_GOOGLE = 14.0 / 1000      # $ par recherche Google intégrée (au-delà de 5000 / mois, Gemini 3 payant)
HOTES = [("generativelanguage.googleapis.com", "Gemini"), ("api.groq.com", "Groq"), ("api.cerebras.ai", "Cerebras"),
         ("integrate.api.nvidia.com", "NVIDIA"), ("api.cohere.ai", "Cohere"), ("kepler.ai.cloud.ovh.net", "OVHcloud"),
         ("api.cloudflare.com", "Cloudflare"), ("openrouter.ai", "OpenRouter"), ("api.anthropic.com", "Claude"),
         ("api.mistral.ai", "Mistral"), ("ollama.com", "Ollama")]
USAGE = {}
RECHERCHES = [0]
_verrou = threading.Lock()


def _tarif(m, jour=None):
    t = tarifs(jour)
    for k in sorted(t, key=len, reverse=True):
        if str(m).startswith(k):
            if "tts" in str(m) and "tts" not in k:       # autre voix Gemini : sortie = audio
                return (1.0, 20.0) if "pro" in str(m) else (0.5, 10.0)
            return t[k]
    return (1.0, 20.0) if "tts" in str(m) else t["gemini-3.5-flash"]


def noter(fourn, modele, lus, ecrits, recherches=0, pensees=0):
    lus, ecrits, pensees = int(lus or 0), int(ecrits or 0), int(pensees or 0)
    with _verrou:
        RECHERCHES[0] += int(recherches or 0)
        if not lus and not ecrits:
            return
        u = USAGE.setdefault((fourn, modele or "?"), [0, 0, 0, 0])
        u[0] += 1
        u[1] += lus
        u[2] += ecrits
        u[3] += pensees


def noter_genai(modele, reponse):
    """Réponse de la bibliothèque google-genai."""
    try:
        m = getattr(reponse, "usage_metadata", None)
        if m is None:
            return
        g = getattr(getattr(reponse, "candidates", [None])[0] if getattr(reponse, "candidates", None) else None, "grounding_metadata", None)
        rech = len(getattr(g, "web_search_queries", None) or []) if g else 0
        mv = str(getattr(reponse, "model_version", "") or "")
        if "latest" in str(modele) and mv:
            modele = mv.replace("models/", "")
        noter("Gemini", modele, getattr(m, "prompt_token_count", 0),
              (getattr(m, "candidates_token_count", 0) or 0) + (getattr(m, "thoughts_token_count", 0) or 0), rech,
              getattr(m, "thoughts_token_count", 0) or 0)
    except Exception:
        pass


def _lire(url, corps, d):
    h = next((n for x, n in HOTES if x in url), None)
    if not h or not isinstance(d, dict):
        return
    modele = ""
    try:
        modele = json.loads(corps or "{}").get("model", "")
    except Exception:
        pass
    if h == "Gemini":
        import re
        modele = (re.search(r"models/([^:/?]+)", url) or [None, modele])[1]
        if "latest" in str(modele) and d.get("modelVersion"):
            modele = str(d["modelVersion"]).replace("models/", "")
        m = d.get("usageMetadata") or {}
        return noter(h, modele, m.get("promptTokenCount"), (m.get("candidatesTokenCount") or 0) + (m.get("thoughtsTokenCount") or 0),
                     0, m.get("thoughtsTokenCount") or 0)
    if h == "Cloudflare":
        modele = url.split("/ai/run/")[-1] if "/ai/run/" in url else modele
    u = d.get("usage") or (d.get("result") or {}).get("usage") or {}
    noter(h, modele, u.get("prompt_tokens", u.get("input_tokens")), u.get("completion_tokens", u.get("output_tokens")))


_installe = [False]


def installer():
    if _installe[0]:
        return
    _installe[0] = True
    try:
        import requests
        orig = requests.Session.send

        def send(self, req, **kw):
            r = orig(self, req, **kw)
            try:
                if req.method == "POST" and r.ok and "json" in r.headers.get("content-type", "") and any(x in req.url for x, _ in HOTES):
                    corps = req.body.decode("utf-8", "ignore") if isinstance(req.body, bytes) else (req.body or "")
                    _lire(req.url, corps, r.json())
            except Exception:
                pass
            return r
        requests.Session.send = send
    except Exception:
        pass
    atexit.register(rapport)


def bilan():
    lignes = sorted(([f, m, *u] for (f, m), u in USAGE.items()), key=lambda x: -x[3])
    tot = [sum(x[2] for x in lignes), sum(x[3] for x in lignes), sum(x[4] for x in lignes), sum(x[5] for x in lignes)]
    payant = os.getenv("GEMINI_PAYANT") == "1"
    reel = sum((x[3] * _tarif(x[1])[0] + x[4] * _tarif(x[1])[1]) / 1e6 for x in lignes if x[0] == "Gemini" and payant)
    reel += sum((x[3] * 3 + x[4] * 15) / 1e6 for x in lignes if x[0] == "Claude")
    si = lambda m: (tot[1] * TARIFS[m][0] + tot[2] * TARIFS[m][1]) / 1e6 + RECHERCHES[0] * RECHERCHE_GOOGLE
    return {"lignes": [{"fourn": a, "modele": b, "appels": c, "lus": d, "ecrits": e, "pensees": g} for a, b, c, d, e, g in lignes],
            "tot": {"appels": tot[0], "lus": tot[1], "ecrits": tot[2], "pensees": tot[3]}, "recherches": RECHERCHES[0],
            "reel": reel, "si25": si("gemini-2.5-flash"), "si35": si("gemini-3.5-flash"), "payant": payant}


def rapport():
    if not USAGE:
        return
    b = bilan()
    script = " ".join(sys.argv[:2])[-60:]
    usd = lambda x: f"{x:.4f}" if x < 0.01 else f"{x:.2f}"
    fr = lambda n: f"{n:,}".replace(",", " ")
    seuil = float(os.getenv("COUT_ALERTE_USD") or 1)
    alerte = b["payant"] and b["reel"] > seuil
    md = [f"### 💶 Coût IA — {script}", "", "| Fournisseur | Modèle | Appels | Jetons lus | Jetons écrits (facturés) | dont réflexion |",
          "|---|---|---:|---:|---:|---:|"]
    md += [f"| {x['fourn']} | {x['modele']} | {x['appels']} | {fr(x['lus'])} | {fr(x['ecrits'])} | {fr(x['pensees'])} |" for x in b["lignes"]]
    md += [f"| **Total** | | **{b['tot']['appels']}** | **{fr(b['tot']['lus'])}** | **{fr(b['tot']['ecrits'])}** | **{fr(b['tot']['pensees'])}** |", ""]
    if alerte:
        md += [f"> ⚠️ **Run coûteux : {usd(b['reel'])} $ (seuil {seuil:g} $).** Le run continue (qualité d'abord) ; "
               "regarde la colonne « réflexion » pour voir où part l'argent.", ""]
        print(f"::warning::Run coûteux : {usd(b['reel'])} $ d'IA (seuil {seuil:g} $) — le run continue")
    md += [
           f"- **Coût réel de ce run : {usd(b['reel'])} $**" + (" (Gemini au tarif payant)" if b["payant"] else " (tout gratuit)"),
           f"- Si tout passait par Gemini payant : **{usd(b['si25'])} $** en 2.5 Flash, {usd(b['si35'])} $ en 3.5 Flash"
           + (f" (dont {b['recherches']} recherche(s) Google)" if b["recherches"] else ""), ""]
    print("\n".join(md).replace("**", ""))
    try:
        if os.getenv("GITHUB_STEP_SUMMARY"):
            open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8").write("\n".join(md) + "\n")
    except Exception:
        pass
    try:
        f = os.getenv("COUT_IA_JSON")
        if f:
            avant = json.load(open(f, encoding="utf-8")) if os.path.exists(f) else {"runs": []}
            avant["runs"].append({"script": script, "date": datetime.now(timezone.utc).isoformat(), **b})
            json.dump(avant, open(f, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass
