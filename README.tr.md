<img src="docs/images/logo.png" width="120" alt="Berkut Vision kartal logosu">

# Berkut Token Report

[English](README.md) · **Türkçe**

Yapay zekâ kodlama araçlarınızın token geçmişini kalıcı olarak saklar. Claude Code, kayıtlarını varsayılan olarak 30 gün sonra siler; onlardan alınan sayılar kalır. Program, **Claude Code**, **OpenAI Codex** ve **Google Antigravity** araçlarının bilgisayarınızda zaten tuttuğu kayıtları okur, sayaçları yerel bir arşive yazar ve çevrimdışı bir panelde gösterir.

Masaüstü uygulamalarındaki, kod düzenleyicilerdeki ve Windows terminalindeki kodlama oturumları her sağlayıcı için birlikte sayılır. ChatGPT, Claude ve Gemini'deki normal sohbetler, bulut oturumları ve WSL içindeki oturumlar sayılmaz.

![Koyu temada genel bakış: toplam token, önbellek oranı, kota çubukları ve günlük kullanım](docs/images/overview-tr-dark.png)

![Aynı sayfa açık temada](docs/images/overview-tr-light.png)

*Görsellerdeki bütün veriler uydurmadır.*

## Kurulum

### Windows 10 ya da 11

PowerShell'i açıp yapıştırın:

```powershell
irm https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.ps1 | iex
```

Programın kendisi yönetici izni istemez. [uv](https://docs.astral.sh/uv/) ya da Python 3.14 eksikse winget ile kurmadan önce size sorar; bu sırada Windows, uv'nin gerek duyduğu Microsoft bileşeni için bir kez izin isteyebilir. Sonunda panel açılır; sonraki açılışlarda masaüstündeki **Berkut Token Report** kısayolunu kullanın. Bir de tepsi simgesi var; Windows onu [engelleyebilir](#tepsi-simgesi-açılmazsa), geri kalan her şey onsuz da çalışır. Kurulum iletileri İngilizcedir; program, Türkçe Windows'ta Türkçe açılır.

### macOS (deneysel)

Terminal'i açıp yapıştırın:

```bash
curl -fsSL https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.sh | sh
```

`sudo` kullanmaz. [uv](https://docs.astral.sh/uv/) ya da Python 3.14 eksikse nasıl kuracağını (Homebrew varsa onunla) söyler ve önce size sorar. Sonunda panel açılır. Mac'te simge yoktur; paneli sonra `~/.berkut-token-report/berkut-token-report open` ile açın.

İki betik de kodun o anki hâlini değil, betikte adı yazan belirli bir sürümü kurar. İsterseniz [elle de kurabilirsiniz](docs/GUIDE.md#install-by-hand) (İngilizce).

<details>
<summary><b>Önce indirip okumak isterseniz</b></summary>

Windows, satırları tek tek çalıştırın:

```powershell
irm https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.ps1 -OutFile berkut-install.ps1
notepad berkut-install.ps1
powershell -ExecutionPolicy Bypass -File .\berkut-install.ps1
```

macOS (metni <kbd>q</kbd> ile kapatın):

```bash
curl -fsSL https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.sh -o berkut-install.sh
less berkut-install.sh
sh berkut-install.sh
```

</details>

### Güncelleme ve kaldırma

- **Güncelleme:** aynı komutu yeniden çalıştırın. 1.0.0b1 ve 1.0.0b2'den geliyorsanız komut, arşivinizi ve ayarlarınızı yeni `.berkut-token-report` klasörüne kopyalar. Eski klasör silinmez; panel geçmişinizi gösterince kendiniz silebilirsiniz.
- **Windows'ta kaldırma:** `& "$HOME\.berkut-token-report\berkut-token-report.cmd" uninstall`. Görevler ve kısayol kalkar, arşiviniz kalır. Arşivi de silmek için `%USERPROFILE%\.berkut-token-report` klasörünü silin.
- **macOS'ta kaldırma:** `~/.berkut-token-report/berkut-token-report uninstall`. Arka plan görevi kalkar, arşiviniz kalır. Arşivi de silmek için `~/.berkut-token-report` klasörünü silin.

> **Beta sürümü.** Windows'ta denendi. macOS desteği deneyseldir: kurulum, token sayımı, panel, Claude ve Codex kotası ve arka plan görevi Apple işlemcili tek bir Mac'te (macOS 27) çalıştı; ama menü çubuğu simgesi yok, ayarlar yalnız komutla değişir ve Claude kotası için `claude` komut satırı aracında ayrıca `/login` gerekir.

## Neler var

- **Kalıcı geçmiş.** Claude Code eski kayıtlarını siler; onlardan alınan sayaçlar arşivinizde kalır.
- **Üç araç için tek panel.** Gün, model, proje, ajan ve oturuma göre kullanım; dışa aktarma.
- **Kota.** Her planın 5 saatlik ve haftalık sınırı, sıfırlanma zamanıyla.
- **Etiketli sayılar.** Her değer doğrulanmış, tahmini ya da belirsiz olarak işaretlenir. Hesaplanamayan değer sıfır gösterilmez.
- **API liste fiyatı karşılığı.** Abonelik ödemenizden ayrı gösterilir.
- **Kendi kendine çalışır.** Arka planda 5 dakikada bir sayar, pencere açmaz. Tepsi simgesi isteğe bağlıdır.

## Gizlilik

İstemler, yanıtlar, araç çıktıları ve parolalar saklanmaz; kullanımınız hiçbir yere yüklenmez. Arşivde model adları, proje klasörü adları, dosya yolları ve saatler bulunur; onu özel bir dosya sayın.

Token sayımı yalnız yerel dosyalardan yapılır. **Kota bunun istisnasıdır:** program, oturumunuzun açık olduğu Claude Code ve Codex komut satırı araçlarını yaklaşık 30 dakikada bir çalıştırır, bu araçlar da kendi sunucularına bağlanır. Antigravity sorgusu başlangıçta kapalıdır. Hepsi **Ayarlar** sayfasından açılıp kapatılır.

- **Claude kotası için Claude Code 2.1.347 ya da daha yenisi gerekir.** 2.1.346 bu bilgiyi vermez. Token sayımı iki durumda da çalışır.
- **İsteğe bağlı yedek yöntem kotanızdan biraz harcar.** Başlangıçta kapalı olan `claude_quota_model_fallback` ayarını açarsanız, Claude kota sorularını reddettiği sürece en çok 30 dakikada bir ve "Şimdi güncelle" dediğinizde Haiku modeline çok küçük bir istek gönderilir.

Yalnız masaüstü uygulamasını kullanıyorsanız ve komut satırı aracı yoksa token yine sayılır, ama kota boş kalabilir. Codex bunun dışındadır: kullandıkça kotasını oturum kayıtlarına da yazar.

## Tepsi simgesi açılmazsa

Simge, imzasız bir dosya içeren Pillow paketini kullanır. Akıllı Uygulama Denetimi ya da kurum ilkesi bu dosyayı engelleyebilir; kurulum o zaman `TEPSİ AÇILMADI` der. Sayım ve panel yine çalışır; masaüstü kısayolunu kullanın.

Başka bir sorunda:

```powershell
& "$HOME\.berkut-token-report\berkut-token-report.cmd" doctor
```

macOS'ta: `~/.berkut-token-report/berkut-token-report doctor`

Bütün komutlar, ayarlar ve bilinen sınırlamalar İngilizce belgelerde: [kullanım kılavuzu](docs/GUIDE.md), [sınırlamalar](docs/LIMITATIONS.md).

## Sorumluluk size aittir

- Program ücretsizdir ve **olduğu gibi, hiçbir garanti verilmeden** sunulur. [Lisans](LICENSE) zararlardan doğan sorumluluğu da kabul etmez.
- Bu bir beta sürümüdür. Önce kodu inceleyin ya da bir deneme bilgisayarında deneyin; size uygun olup olmadığına kendiniz karar verin. İş bilgisayarına kurmadan önce izin alın.
- Token, kota ve maliyet değerleri yalnız bilgi içindir. Faturalama, muhasebe ya da sağlayıcıya itiraz için kullanmayın; geçerli olan, sağlayıcının kendi kayıtlarıdır.
- Kota sorguları komut satırı araçlarını sizin hesaplarınızla çalıştırır. Sağlayıcıların koşullarına uymak size aittir; sorguları kapatabilirsiniz.
- Kaybetmek istemediğiniz verilerin yedeğini kendiniz alın.

## Lisans

Kod [MIT](LICENSE) lisanslıdır; Berkut Vision adı ve logosu bu lisansa dahil değildir. Bağımsız bir projedir; Anthropic, OpenAI ya da Google ile bağlantısı yoktur ve onlar tarafından desteklenmez; ürün adları sahiplerine aittir.
