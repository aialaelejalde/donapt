"""Selects pages of technical PDF documents for legal review."""

import re
import unicodedata

from backend.settings import LEGAL_EDGE_PAGES

# Legal vocabulary in nine languages and copyright symbols.
_PATTERNS = (
    (re.compile(
        "(?<!\\w)(?:(?:copyrights?|all rights reserved|intellectual property|license agreements?|"
        "licence agreements?|unauthori[sz]ed reproduction|unauthori[sz]ed distribution|"
        "reproduction prohibited|reproduction of (?:this|the) (?:document|manual|publication)|"
        "without (?:prior )?written (?:permission|consent|authori[sz]ation)|prior written consent|"
        "disclosure to third parties|data mining|text mining|automated (?:access|processing)|"
        "information retrieval systems?|artificial intelligence|machine learning|commercial use|"
        "non commercial|for commercial purposes|personal use|internal use|private use|educational use|"
        "terms of use|terms and conditions|legal notice|legal disclaimer|confidential (?:document|"
        "information|material)|for the purchaser only|(?:this|the) (?:document|manual) (?:may|must|"
        "shall) not be (?:copied|shared|transmitted|published|uploaded|reproduced)|"
        "not be shared with external (?:services?|providers?)|all or part of (?:this|the) (?:document|"
        "manual)|(?:table|section|form) (?:may|can|should) be copied)|"
        "(?:without (?:the )?prior written (?:permission|consent|authori[sz]ation)|"
        "print a copy of the (?:tables?|forms?)))(?!\\w)"
    ), False),
    (re.compile(
        "(?<!\\w)(?:(?:derechos de autor|(?:todos los )?derechos reservados|propiedad intelectual|"
        "contrato de licencia|acuerdo de licencia|reproduccion no autorizada|distribucion no autorizada|"
        "reproduccion prohibida|prohibida la reproduccion|reproduccion de (?:este|el) (?:documento|"
        "manual)|cesion de (?:este|el) (?:documento|manual) a terceros|divulgacion a terceros|"
        "sin (?:previa )?autorizacion escrita|sin permiso escrito|sin consentimiento escrito|"
        "sin autorizacion previa|consentimiento previo por escrito|mineria de (?:datos|textos)|"
        "procesamiento automatizado|acceso automatizado|sistemas? de recuperacion de informacion|"
        "inteligencia artificial|aprendizaje automatico|uso comercial|fines comerciales|no comercial|"
        "uso personal|uso interno|uso privado|uso educativo|condiciones de uso|terminos de uso|"
        "terminos y condiciones|aviso legal|documento confidencial|informacion confidencial|(?:este|"
        "el) (?:documento|manual) no (?:se )?(?:podra|puede|debe) (?:copiar|compartir|publicar|"
        "transmitir|reproducir)|(?:tabla|seccion|formulario) (?:se puede|puede|debe) copiar)|"
        "(?:sin (?:la )?autorizacion previa por escrito|compartalo con otros usuarios))(?!\\w)"
    ), False),
    (re.compile(
        "(?<!\\w)(?:droits? d auteur|tous droits reserves|propriete intellectuelle|contrat de licence|"
        "accord de licence|reproduction non autorisee|distribution non autorisee|reproduction interdite|"
        "interdiction de reproduction|reproduction de ce (?:document|manuel)|reproduction du manuel|"
        "sans (?:autorisation|consentement) (?:ecrit|ecrite|prealable)|divulgation a des tiers|"
        "communication a des tiers|fouille de (?:textes|donnees)|traitement automatise|acces automatise|"
        "systemes? de recherche d information|intelligence artificielle|apprentissage automatique|"
        "usage commercial|utilisation commerciale|fins commerciales|non commercial(?:e)?|"
        "usage personnel|usage interne|usage prive|usage educatif|conditions d utilisation|"
        "conditions generales|mentions legales|avis juridique|document confidentiel|"
        "informations? confidentielles?|ce (?:document|manuel) ne (?:peut|doit) pas etre (?:copie|"
        "reproduit|diffuse|transmis)|(?:tableau|formulaire|section) peut etre copie(?:e)?)(?!\\w)"
    ), False),
    (re.compile(
        "(?<!\\w)(?:urheberrecht(?:e|lich|lichen)?|alle rechte vorbehalten|geistiges eigentum|"
        "lizenzvertrag|lizenzvereinbarung|unerlaubte vervielfaltigung|unzulassige vervielfaltigung|"
        "vervielfaltigung verboten|vervielfaltigung (?:dieses|des) (?:handbuchs|dokuments)|"
        "weitergabe (?:dieses|des) (?:handbuchs|dokuments) an dritte|offenlegung gegenuber dritten|"
        "ohne (?:vorherige )?schriftliche (?:zustimmung|genehmigung|erlaubnis)|text und data mining|"
        "automatisiert(?:e|er|en) (?:zugriff|verarbeitung)|informationsabrufsystem(?:e|en)?|"
        "kunstliche intelligenz|maschinelles lernen|kommerzielle[nr]? (?:nutzung|zwecke|verwendung)|"
        "gewerbliche[nr]? (?:nutzung|zwecke|verwendung)|nicht kommerziell(?:e|en)?|privat(?:e|"
        "en) nutzung|personlich(?:e|en) nutzung|intern(?:e|en) (?:nutzung|verwendung)|bildungszwecke|"
        "nutzungsbedingungen|geschaftsbedingungen|rechtliche[nr]? hinweis(?:e)?|"
        "vertrauliche (?:informationen|dokumente)|(?:tabelle|formular|"
        "abschnitt) darf kopiert werden)(?!\\w)"
    ), False),
    (re.compile(
        "(?<!\\w)(?:direitos? (?:de autor|autorais)|todos os direitos reservados|propriedade intelectual|"
        "contrato de licenca|acordo de licenca|reproducao nao autorizada|distribuicao nao autorizada|"
        "reproducao proibida|proibida a reproducao|reproducao (?:deste|do) (?:documento|manual)|"
        "divulgacao (?:deste|do) (?:documento|manual) a terceiros|divulgacao a terceiros|"
        "sem autorizacao (?:previa|escrita)|sem permissao escrita|sem consentimento escrito|"
        "mineracao de (?:dados|texto)|processamento automatizado|acesso automatizado|"
        "sistemas? de recuperacao de informacao|inteligencia artificial|aprendizagem automatica|"
        "aprendizado de maquina|uso comercial|fins comerciais|nao comercial|uso pessoal|uso interno|"
        "uso privado|uso educativo|termos de uso|termos de utilizacao|termos e condicoes|aviso legal|"
        "documento confidencial|informacoes? confidenciais|(?:este|o) (?:documento|manual) nao (?:pode|"
        "podera|deve) ser (?:copiado|reproduzido|divulgado|transmitido)|(?:tabela|secao|"
        "formulario) pode ser copiad[oa])(?!\\w)"
    ), False),
    (re.compile(
        "(?<!\\w)(?:diritt[oi] d autore|tutti i diritti riservati|proprieta intellettuale|"
        "contratto di licenza|accordo di licenza|riproduzione non autorizzata|"
        "distribuzione non autorizzata|riproduzione vietata|vietata la riproduzione|riproduzione (?:del|"
        "di questo) (?:manuale|documento)|divulgazione a terzi|cessione a terzi|"
        "senza previa autorizzazione|senza autorizzazione scritta|senza consenso scritto|"
        "estrazione di (?:dati|testi)|elaborazione automatizzata|accesso automatizzato|"
        "sistem[ai] di recupero delle informazioni|intelligenza artificiale|apprendimento automatico|"
        "uso commerciale|scopi commerciali|non commerciale|uso personale|uso interno|uso privato|"
        "uso didattico|condizioni d uso|termini di utilizzo|termini e condizioni|avviso legale|"
        "documento riservato|informazioni riservate|(?:questo|il) (?:documento|"
        "manuale) non puo essere (?:copiato|riprodotto|diffuso|trasmesso)|(?:tabella|modulo|"
        "sezione) puo essere copiat[oa])(?!\\w)"
    ), False),
    (re.compile(
        "(?<!\\w)(?:auteursrecht(?:en)?|alle rechten voorbehouden|intellectuele eigendom|"
        "licentieovereenkomst|ongeautoriseerde reproductie|ongeautoriseerde verspreiding|"
        "reproductie verboden|reproductie van (?:dit|het) (?:document|handboek)|verstrekking aan derden|"
        "openbaarmaking aan derden|zonder (?:voorafgaande )?schriftelijke toestemming|"
        "zonder voorafgaande toestemming|(?:document|handboek) zonder toestemming aan derden|"
        "tekst en datamining|datamining|geautomatiseerde (?:toegang|verwerking)|"
        "kunstmatige intelligentie|machinaal leren|commercieel gebruik|commerciele doeleinden|"
        "niet commercieel|persoonlijk gebruik|intern gebruik|privegebruik|educatief gebruik|"
        "gebruiksvoorwaarden|algemene voorwaarden|juridische kennisgeving|vertrouwelijke (?:informatie|"
        "documenten)|(?:dit|het) (?:document|handboek) mag niet worden (?:gekopieerd|gereproduceerd|"
        "verspreid|gedeeld)|(?:tabel|formulier|sectie) mag worden gekopieerd)(?!\\w)"
    ), False),
    (re.compile(
        "版权|著作权|版权所有|保留所有权利|知识产权|许可协议|许可证协议|未经授权复制|未经许可复制|禁止复制本手册|禁止复制本文件|未经授权，不得将本手册|未经授权不得将本手册|未经书面授权|"
        "未经书面许可|未经书面同意|向第三方披露|向第三方提供本手册|数据挖掘|文本挖掘|自动化访问|信息检索系统|人工智能|机器学习|商业用途|商业使用|非商业用途|个人使用|内部使用|私人使用|"
        "教育用途|使用条款|使用条件|法律声明|免责声明|保密文件|保密信息|不得复制本手册|不得复制本文件"
    ), True),
    (re.compile(
        "著作権|版権|無断転載|権利を留保|知的財産|ライセンス契約|使用許諾契約|無断複製|無断配布|複製禁止|転載禁止|書面による許可なく|書面による同意なく|事前の書面による許可|"
        "第三者への提供|第三者への開示|データマイニング|テキストマイニング|自動アクセス|情報検索システム|人工知能|機械学習|商用利用|商業目的|非商用|個人利用|個人使用|内部利用|内部使用|"
        "私的使用|教育目的|利用規約|使用条件|法的通知|免責事項|機密文書|機密情報|本書の複製を禁止|本書を複製してはならない"
    ), True),
    (re.compile(
        "\\(c\\)\\s+[^\\n()]{1,90}\\b(?:19|20)\\d{2}\\b"
    ), False),
    (re.compile(
        "©"
    ), False),
)


def select_legal_pages(pages: list[dict]) -> list[dict]:
    """Keep edge pages and legal matches with their neighboring pages."""
    count = len(pages)
    if count <= 2 * LEGAL_EDGE_PAGES:
        return pages

    edges = set(range(LEGAL_EDGE_PAGES)) | set(range(count - LEGAL_EDGE_PAGES, count))
    selected = edges.copy()
    for cjk in (False, True):
        texts = [_normalize(page["text"], cjk=cjk) for page in pages]
        patterns = [pattern for pattern, is_cjk in _PATTERNS if is_cjk == cjk]
        for index, text in enumerate(texts):
            if index not in edges and any(pattern.search(text) for pattern in patterns):
                selected.update(range(index - 1, index + 2))

        separator = "" if cjk else " "
        for index, (left, right) in enumerate(zip(texts, texts[1:])):
            neighbors = range(max(0, index - 1), min(count, index + 3))
            if all(neighbor in selected for neighbor in neighbors):
                continue
            joined = left + separator + right
            right_start = len(left) + len(separator)
            if any(
                match.start() < len(left) and match.end() > right_start
                for pattern in patterns for match in pattern.finditer(joined)
            ):
                selected.update(neighbors)
    return [pages[index] for index in sorted(selected)]


def _normalize(text: str, *, cjk: bool) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    if not cjk:
        text = "".join(
            char for char in unicodedata.normalize("NFD", text)
            if unicodedata.category(char) != "Mn"
        )
        text = re.sub(r"['’‘ʼ\-‐‑‒–—−\u00ad]", " ", text)
    return " ".join(text.split())
