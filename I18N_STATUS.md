# Interface translation status

N13 ships 62 selectable interface locales and **all 62 are complete**: every one of
the 1,125 keys in the en-US source catalog is translated in every locale, so no
translated locale ever falls back to English at runtime.

`tests/test_i18n_locales.py` enforces the target: exactly 62 unique locales, exactly
1,125 keys per locale, no missing keys, no empty values, no value left in English
(approved technical terms excepted), placeholder parity with the source catalog,
valid plural-suffix structure, valid Unicode and balanced markup, plus genuine
regional distinctness where two locales share a language. The test is deliberately
strict — a partially translated catalog fails instead of passing quietly — and the
suite now passes in full (449 passed, 1 skipped).

## Catalog layout

* `ui/frontend/js/i18n.js` — the locale registry (code, native name, English name,
  direction, selector group) and the two original full catalogs, `en-US` and `fa-IR`.
* `ui/frontend/js/i18n/catalogs-*.js` — one module per region; each module holds one
  `I18N.registerLocale("<code>", { … })` block per locale, in source-key order.
* `tools/i18n_author.py` — authoring helper (build time only, standard library only).
* `tools/i18n_allowlist.py` — the reviewed list of values that are correctly
  identical to English, shared by the helper and the contract test so the two
  cannot drift.

Nothing in the runtime calls a translation service; every catalog is a static file,
so the interface works offline.

## Finishing a locale

```bash
python tools/i18n_author.py --missing tr-TR        # ordered keys still needed
# write i18n-work/src/tr-TR.txt — one translated value per line, in that order
python tools/i18n_author.py --apply tr-TR          # validate, then rewrite the block
python -m pytest tests/test_i18n_locales.py -k tr-TR
```

`--apply` refuses to write when a value is missing, empty, still English, or when the
placeholders do not match the source, so a bad batch cannot reach the catalog.

## Translation quality

The catalogs that are complete were machine-assisted translations, reviewed for
terminology consistency, placeholder integrity, script correctness and plural
behaviour — but **they have not been reviewed by native speakers**. Native review is
still recommended before any of them is presented as professionally localised,
particularly for the informal/formal address form (German *du*, French *vous*,
Spanish *tú*) and for in-product terminology that differs between regions.

Regional variants are kept genuinely distinct rather than duplicated:

* `pt-PT` and `pt-BR` differ in vocabulary (`ficheiro`/`arquivo`, `guardar`/`salvar`,
  `eliminar`/`excluir`, `definições`/`configurações`) and in verb forms
  (`a decorrer`/`em andamento`).
* `zh-CN` and `zh-TW` differ in script and vocabulary (`队列`/`佇列`, `文件夹`/`資料夾`,
  `设置`/`設定`, `默认`/`預設`, `服务器`/`伺服器`).
* `id-ID` and `ms-MY` use their own vocabulary (`unduhan`/`muat turun`,
  `antrean`/`baris gilir`, `pengaturan`/`tetapan`, `berkas`/`fail`).
* `sr-RS` is written in Cyrillic, `hr-HR` and `bs-BA` in Latin; each is a separate
  catalog, not a transliteration of another (`Ред`/`Red`, `Завршено`/`Dovršeno`/`Završeno`).
* `ckb-IR` and `ckb-IQ` are separate Sorani catalogs, kept distinct by regional
  vocabulary: `ckb-IR` uses `بوخچە` / `تۆڕ` / `بەروار` / `پاڵاوتن` / `نوێکردنەوە` /
  `پێوەکراو` / `وێبگەڕ`, while `ckb-IQ` uses `فۆڵدەر` / `شەبەکە` / `ڕێکەوت` /
  `فلتەر` / `ئاپدەیت` / `ئێکستێنشن` / `براوزەر`, plus `لۆگ` for the Logs feature.
  The substitution is applied to every key that uses the term, so no label mixes
  the two registers. The test requires at least 100 differing values so one
  cannot be a copy of the other (currently 111).

## Coverage

| Locale | Language | Direction | Translated | Missing | Empty | Coverage |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| `en-US` | English (English) | ltr | 1125 | 0 | 0 | 100.0% |
| `fa-IR` | فارسی (Persian) | rtl | 1125 | 0 | 0 | 100.0% |
| `ar` | العربية (Arabic) | rtl | 1125 | 0 | 0 | 100.0% |
| `es-ES` | Español (Spanish) | ltr | 1125 | 0 | 0 | 100.0% |
| `fr-FR` | Français (French) | ltr | 1125 | 0 | 0 | 100.0% |
| `de-DE` | Deutsch (German) | ltr | 1125 | 0 | 0 | 100.0% |
| `pt-PT` | Português (Portuguese (Portugal)) | ltr | 1125 | 0 | 0 | 100.0% |
| `pt-BR` | Português (Brasil) (Portuguese (Brazil)) | ltr | 1125 | 0 | 0 | 100.0% |
| `ru-RU` | Русский (Russian) | ltr | 1125 | 0 | 0 | 100.0% |
| `it-IT` | Italiano (Italian) | ltr | 1125 | 0 | 0 | 100.0% |
| `nl-NL` | Nederlands (Dutch) | ltr | 1125 | 0 | 0 | 100.0% |
| `pl-PL` | Polski (Polish) | ltr | 1125 | 0 | 0 | 100.0% |
| `tr-TR` | Türkçe (Turkish) | ltr | 1125 | 0 | 0 | 100.0% |
| `zh-CN` | 简体中文 (Chinese (Simplified)) | ltr | 1125 | 0 | 0 | 100.0% |
| `zh-TW` | 繁體中文 (Chinese (Traditional)) | ltr | 1125 | 0 | 0 | 100.0% |
| `ja-JP` | 日本語 (Japanese) | ltr | 1125 | 0 | 0 | 100.0% |
| `ko-KR` | 한국어 (Korean) | ltr | 1125 | 0 | 0 | 100.0% |
| `hi-IN` | हिन्दी (Hindi) | ltr | 1125 | 0 | 0 | 100.0% |
| `ur-PK` | اردو (Urdu) | rtl | 1125 | 0 | 0 | 100.0% |
| `bn-BD` | বাংলা (Bengali) | ltr | 1125 | 0 | 0 | 100.0% |
| `pa-IN` | ਪੰਜਾਬੀ (Punjabi) | ltr | 1125 | 0 | 0 | 100.0% |
| `gu-IN` | ગુજરાતી (Gujarati) | ltr | 1125 | 0 | 0 | 100.0% |
| `mr-IN` | मराठी (Marathi) | ltr | 1125 | 0 | 0 | 100.0% |
| `ta-IN` | தமிழ் (Tamil) | ltr | 1125 | 0 | 0 | 100.0% |
| `te-IN` | తెలుగు (Telugu) | ltr | 1125 | 0 | 0 | 100.0% |
| `kn-IN` | ಕನ್ನಡ (Kannada) | ltr | 1125 | 0 | 0 | 100.0% |
| `ml-IN` | മലയാളം (Malayalam) | ltr | 1125 | 0 | 0 | 100.0% |
| `th-TH` | ไทย (Thai) | ltr | 1125 | 0 | 0 | 100.0% |
| `vi-VN` | Tiếng Việt (Vietnamese) | ltr | 1125 | 0 | 0 | 100.0% |
| `id-ID` | Bahasa Indonesia (Indonesian) | ltr | 1125 | 0 | 0 | 100.0% |
| `ms-MY` | Bahasa Melayu (Malay) | ltr | 1125 | 0 | 0 | 100.0% |
| `fil-PH` | Filipino (Filipino) | ltr | 1125 | 0 | 0 | 100.0% |
| `az-AZ` | Azərbaycanca (Azerbaijani) | ltr | 1125 | 0 | 0 | 100.0% |
| `kk-KZ` | Қазақша (Kazakh) | ltr | 1125 | 0 | 0 | 100.0% |
| `uz-UZ` | Oʻzbekcha (Uzbek) | ltr | 1125 | 0 | 0 | 100.0% |
| `uk-UA` | Українська (Ukrainian) | ltr | 1125 | 0 | 0 | 100.0% |
| `cs-CZ` | Čeština (Czech) | ltr | 1125 | 0 | 0 | 100.0% |
| `sk-SK` | Slovenčina (Slovak) | ltr | 1125 | 0 | 0 | 100.0% |
| `hu-HU` | Magyar (Hungarian) | ltr | 1125 | 0 | 0 | 100.0% |
| `ro-RO` | Română (Romanian) | ltr | 1125 | 0 | 0 | 100.0% |
| `bg-BG` | Български (Bulgarian) | ltr | 1125 | 0 | 0 | 100.0% |
| `el-GR` | Ελληνικά (Greek) | ltr | 1125 | 0 | 0 | 100.0% |
| `sr-RS` | Српски (Serbian) | ltr | 1125 | 0 | 0 | 100.0% |
| `hr-HR` | Hrvatski (Croatian) | ltr | 1125 | 0 | 0 | 100.0% |
| `bs-BA` | Bosanski (Bosnian) | ltr | 1125 | 0 | 0 | 100.0% |
| `sq-AL` | Shqip (Albanian) | ltr | 1125 | 0 | 0 | 100.0% |
| `mk-MK` | Македонски (Macedonian) | ltr | 1125 | 0 | 0 | 100.0% |
| `sv-SE` | Svenska (Swedish) | ltr | 1125 | 0 | 0 | 100.0% |
| `nb-NO` | Norsk bokmål (Norwegian Bokmål) | ltr | 1125 | 0 | 0 | 100.0% |
| `da-DK` | Dansk (Danish) | ltr | 1125 | 0 | 0 | 100.0% |
| `fi-FI` | Suomi (Finnish) | ltr | 1125 | 0 | 0 | 100.0% |
| `lt-LT` | Lietuvių (Lithuanian) | ltr | 1125 | 0 | 0 | 100.0% |
| `lv-LV` | Latviešu (Latvian) | ltr | 1125 | 0 | 0 | 100.0% |
| `et-EE` | Eesti (Estonian) | ltr | 1125 | 0 | 0 | 100.0% |
| `af-ZA` | Afrikaans (Afrikaans) | ltr | 1125 | 0 | 0 | 100.0% |
| `he-IL` | עברית (Hebrew) | rtl | 1125 | 0 | 0 | 100.0% |
| `sw-KE` | Kiswahili (Swahili) | ltr | 1125 | 0 | 0 | 100.0% |
| `am-ET` | አማርኛ (Amharic) | ltr | 1125 | 0 | 0 | 100.0% |
| `ha-NG` | Hausa (Hausa) | ltr | 1125 | 0 | 0 | 100.0% |
| `yo-NG` | Yorùbá (Yoruba) | ltr | 1125 | 0 | 0 | 100.0% |
| `ckb-IR` | کوردی (ئێران) (Kurdish (Iran)) | rtl | 1125 | 0 | 0 | 100.0% |
| `ckb-IQ` | کوردی (عێراق) (Kurdish (Iraq)) | rtl | 1125 | 0 | 0 | 100.0% |

**Total translated values across all catalogs:** 69,750 of 69,750
(100% of the full matrix).
