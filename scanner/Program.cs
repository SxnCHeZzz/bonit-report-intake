// Single-file adapter of ScanFDB's DatabaseScanner. No interactive console or CSV.
using Dapper;
using FirebirdSql.Data.FirebirdClient;
using System.Text;
using System.Text.Json;

Encoding.RegisterProvider(CodePagesEncodingProvider.Instance);
if (args is ["--self-test"])
{
    Console.WriteLine(JsonSerializer.Serialize(new {version=1, charset=Encoding.GetEncoding(1251).CodePage,
        driver=typeof(FbConnection).Assembly.GetName().Name, mapper=typeof(SqlMapper).Assembly.GetName().Name}));
    return 0;
}
var user = Environment.GetEnvironmentVariable("BONIT_FB_USER");
var password = Environment.GetEnvironmentVariable("BONIT_FB_PASSWORD");
if (args.Length != 1 || !File.Exists(args[0])) return 2;
if (string.IsNullOrWhiteSpace(user) || string.IsNullOrEmpty(password)) return 3;
using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(110));
bool opened = false;
foreach (var charset in new[] { "WIN1251", "UTF8", "NONE" })
foreach (var dialect in new[] { 3, 1 })
{
    if (timeout.IsCancellationRequested) return 4;
    try
    {
        var settings = new FbConnectionStringBuilder {
            DataSource = "127.0.0.1", Port = 3050, Database = Path.GetFullPath(args[0]),
            UserID = user, Password = password, Charset = charset, Dialect = dialect,
            Pooling = false, ConnectionTimeout = 8, NoDatabaseTriggers = true
        };
        using var db = new FbConnection(settings.ToString());
        await db.OpenAsync(timeout.Token);
        opened = true;
        var result = Read(db);
        Console.WriteLine(JsonSerializer.Serialize(result));
        return 0;
    }
    catch (Exception) when (timeout.IsCancellationRequested) { return 4; }
    catch (Exception) { /* retry another encoding */ }
}
return opened ? 5 : 6;

static object Read(FbConnection db)
{
    bool bulls = db.ExecuteScalar<int>("SELECT COUNT(*) FROM RDB$RELATIONS WHERE RDB$RELATION_NAME='G_CONSTB'") > 0;
    string table = bulls ? "G_CONSTB" : "G_CONST";
    int nhoz = 0;
    foreach (var key in new[] { "OWN_NHOZ", "CURRENT_HOZ", "NHOZ", "HOZ_ID", "FARM_ID" })
    {
        var val = db.ExecuteScalar<string>($"SELECT FIRST 1 val FROM {table} WHERE UPPER(TRIM(name))=@key", new {key});
        if (int.TryParse(val?.Trim().Trim('\'','"'), out nhoz) && nhoz > 0) break;
    }
    if (nhoz <= 0) throw new InvalidDataException();
    var owner = db.QuerySingle<Owner>("SELECT im, nobl FROM shoz WHERE nhoz=@nhoz", new {nhoz});
    string? region = null;
    try { region = db.ExecuteScalar<string>("SELECT im FROM sobl WHERE nobl=@id", new {id=owner.NOBL})?.Trim(); }
    catch (FbException) { /* SOBL is optional */ }

    // Some historical databases have no tax columns or breed catalogue.
    List<DirectoryRow>? shoz = null;
    string? district = null;
    Dictionary<string, string>? breedNames = null;
    if (!bulls)
    {
        try
        {
            shoz = db.Query<DirectoryRow>(
                "SELECT FIRST 100001 nobl,nhoz,inn,kpp FROM shoz WHERE nobl>0 AND nhoz>0 AND (inn IS NOT NULL OR kpp IS NOT NULL)")
                .ToList();
            if (shoz.Count > 100000) shoz = null;
        }
        catch (FbException) { }
        try { district = db.ExecuteScalar<string>(
            "SELECT s.im FROM srn s JOIN shoz h ON h.nrn=s.nrn AND h.nobl=s.nobl WHERE h.nhoz=@nhoz", new {nhoz})?.Trim(); }
        catch (FbException) { }
        try { breedNames = db.Query<BreedName>("SELECT npor,im FROM spor WHERE im IS NOT NULL")
            .GroupBy(b => b.NPOR).ToDictionary(g => g.Key.ToString(), g => g.First().IM.Trim()); }
        catch (FbException) { }
    }
    var own = shoz?.FirstOrDefault(h => h.NHOZ == nhoz && h.NOBL == owner.NOBL);
    var metrics = new Dictionary<string, object?>();
    void Measure(string name, Func<object?> read)
    {
        try { metrics[name] = read(); }
        catch (Exception) { metrics[name] = null; }
    }
    string? Last(string sql) => db.ExecuteScalar<DateTime?>(sql)?.ToString("yyyy-MM-dd");
    if (bulls)
    {
        Measure("semen_date", () => Last("SELECT MAX(date_edit) FROM produce"));
        Measure("semen", () => db.Query<Stock>(
            "SELECT FIRST 1 god, SUM(ostatok_doz) dzcnt FROM produce GROUP BY god ORDER BY god DESC")
            .ToDictionary(x => x.GOD.ToString(), x => x.DZCNT));
        Measure("bulls", () => db.ExecuteScalar<int>("SELECT COUNT(*) FROM register WHERE nprizn IN (1,2)"));
    }
    else
    {
        Measure("calving", () => Last("SELECT MAX(date_event) FROM EV_OTEL_REZ"));
        Measure("milk", () => Last("SELECT MAX(date_event) FROM EV_KONTROL"));
        Measure("breeds", () => db.Query<Breed>(
            "SELECT npor, COUNT(npor) cnt FROM register WHERE CAST(nanimal AS VARCHAR(100)) LIKE '4%' AND date_v IS NULL GROUP BY npor")
            .ToDictionary(x => x.NPOR.ToString(), x => x.CNT));
    }
    return new {version=1, type=bulls ? "BULLS" : "SELEX", nhoz, nobl=owner.NOBL,
                farm=owner.IM?.Trim(), region, metrics, district, breedNames,
                inn=own?.INN?.Trim(), kpp=own?.KPP?.Trim(),
                shoz=shoz?.Select(h => new object?[]{h.NOBL,h.NHOZ,h.INN?.Trim(),h.KPP?.Trim()})};
}
sealed class Owner { public string? IM {get;set;} public int NOBL {get;set;} }
sealed class Breed { public int NPOR {get;set;} public int CNT {get;set;} }
sealed class Stock { public int GOD {get;set;} public decimal DZCNT {get;set;} }

sealed class DirectoryRow
{
    public int NOBL { get; set; }
    public double NHOZ { get; set; }
    public string? INN { get; set; }
    public string? KPP { get; set; }
}
sealed class BreedName { public int NPOR { get; set; } public string IM { get; set; } = ""; }
