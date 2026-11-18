"""Real tickers that the live proof asks Yahoo about: every exchange in the table, and
every kind of instrument.

Only public facts are written here: a ticker, the exchange it is listed on, the currency
it trades in and the unit its price is quoted in. Nothing a provider answered is kept.
"""

from dataclasses import dataclass

from stocker.domain.types import InstrumentKind


@dataclass(frozen=True)
class ProofTicker:
    # How Stocker names it: "XLON:VOD".
    canonical: str
    # How Yahoo names it: "VOD.L".
    yahoo: str
    kind: InstrumentKind
    # The major currency its price must arrive in.
    currency: str
    # How many of the units Yahoo quotes it in make one of ``currency``: 1, 100 or 1000.
    unit_scale: int = 1


def _share(canonical: str, yahoo: str, currency: str, unit_scale: int = 1) -> ProofTicker:
    return ProofTicker(canonical, yahoo, "share", currency, unit_scale)


PROOF: tuple[ProofTicker, ...] = (
    # --- North America ---------------------------------------------------------------
    # A class share: Yahoo writes its full stop as a dash.
    _share("XNYS:BRK.B", "BRK-B", "USD"),
    # One for each of Nasdaq's three tiers, which Yahoo tells apart.
    _share("XNAS:AAPL", "AAPL", "USD"),
    _share("XNAS:SOUN", "SOUN", "USD"),
    _share("XNAS:PLUG", "PLUG", "USD"),
    _share("XASE:IMO", "IMO", "USD"),
    ProofTicker("ARCX:SPY", "SPY", "etf", "USD"),
    _share("BATS:CBOE", "CBOE", "USD"),
    # One for each of the over-the-counter tiers, which Yahoo tells apart.
    _share("OTCM:TCEHY", "TCEHY", "USD"),
    _share("OTCM:RHHBY", "RHHBY", "USD"),
    _share("OTCM:CYDY", "CYDY", "USD"),
    _share("OTCM:NSRGY", "NSRGY", "USD"),
    _share("XTSE:SHOP", "SHOP.TO", "CAD"),
    _share("XTSE:RCI.B", "RCI-B.TO", "CAD"),
    _share("XTSX:ARTG", "ARTG.V", "CAD"),
    _share("XCNQ:GTII", "GTII.CN", "CAD"),
    # A depositary receipt of a US company, in Canadian dollars.
    _share("NEOE:AAPL", "AAPL.NE", "CAD"),
    # --- Latin America ---------------------------------------------------------------
    _share("XMEX:WALMEX", "WALMEX.MX", "MXN"),
    _share("BVMF:PETR4", "PETR4.SA", "BRL"),
    _share("XBUE:GGAL", "GGAL.BA", "ARS"),
    _share("XSGO:FALABELLA", "FALABELLA.SN", "CLP"),
    _share("XBOG:ECOPETROL", "ECOPETROL.CL", "COP"),
    # --- Europe ----------------------------------------------------------------------
    # London quotes most shares in pence, and some funds in pounds.
    _share("XLON:VOD", "VOD.L", "GBP", 100),
    ProofTicker("XLON:VUSA", "VUSA.L", "etf", "GBP"),
    _share("XDUB:RYA", "RYA.IR", "EUR"),
    _share("XPAR:MC", "MC.PA", "EUR"),
    _share("XAMS:ASML", "ASML.AS", "EUR"),
    _share("XBRU:ABI", "ABI.BR", "EUR"),
    _share("XLIS:EDP", "EDP.LS", "EUR"),
    _share("XMIL:ENI", "ENI.MI", "EUR"),
    _share("XMAD:SAN", "SAN.MC", "EUR"),
    _share("XETR:SAP", "SAP.DE", "EUR"),
    _share("XETR:VOW3", "VOW3.DE", "EUR"),
    # One company on each of the German regional exchanges Yahoo lists.
    _share("XFRA:SAP", "SAP.F", "EUR"),
    _share("XSTU:SAP", "SAP.SG", "EUR"),
    _share("XHAM:SAP", "SAP.HM", "EUR"),
    _share("XDUS:SAP", "SAP.DU", "EUR"),
    _share("XMUN:SAP", "SAP.MU", "EUR"),
    _share("XHAN:SAP", "SAP.HA", "EUR"),
    _share("XSWX:NESN", "NESN.SW", "CHF"),
    _share("XWBO:EBS", "EBS.VI", "EUR"),
    # The Nordic exchanges write a share class with a dash themselves.
    _share("XSTO:VOLV-B", "VOLV-B.ST", "SEK"),
    _share("XCSE:NOVO-B", "NOVO-B.CO", "DKK"),
    _share("XHEL:NOKIA", "NOKIA.HE", "EUR"),
    _share("XOSL:EQNR", "EQNR.OL", "NOK"),
    _share("XICE:ARION", "ARION.IC", "ISK"),
    _share("XWAR:PKO", "PKO.WA", "PLN"),
    _share("XPRA:CEZ", "CEZ.PR", "CZK"),
    _share("XBUD:OTP", "OTP.BD", "HUF"),
    _share("ASEX:ETE", "ETE.AT", "EUR"),
    _share("XIST:THYAO", "THYAO.IS", "TRY"),
    _share("XTAL:TAL1T", "TAL1T.TL", "EUR"),
    _share("XRIS:SAF1R", "SAF1R.RG", "EUR"),
    _share("XLIT:TEL1L", "TEL1L.VS", "EUR"),
    _share("XBSE:TLV", "TLV.RO", "RON"),
    # --- Asia and the Pacific --------------------------------------------------------
    # Tickers that are numbers, some with leading zeros.
    _share("XTKS:7203", "7203.T", "JPY"),
    _share("XHKG:0700", "0700.HK", "HKD"),
    _share("XSHG:600519", "600519.SS", "CNY"),
    _share("XSHE:000858", "000858.SZ", "CNY"),
    _share("XKRX:005930", "005930.KS", "KRW"),
    _share("XKOS:247540", "247540.KQ", "KRW"),
    _share("XTAI:2330", "2330.TW", "TWD"),
    _share("ROCO:6488", "6488.TWO", "TWD"),
    _share("XSES:D05", "D05.SI", "SGD"),
    _share("XNSE:RELIANCE", "RELIANCE.NS", "INR"),
    _share("XBOM:RELIANCE", "RELIANCE.BO", "INR"),
    _share("XIDX:BBCA", "BBCA.JK", "IDR"),
    _share("XKLS:1155", "1155.KL", "MYR"),
    _share("XBKK:PTT", "PTT.BK", "THB"),
    _share("XSTC:VNM", "VNM.VN", "VND"),
    _share("XASX:BHP", "BHP.AX", "AUD"),
    _share("XNZE:FPH", "FPH.NZ", "NZD"),
    # --- Africa and the Middle East --------------------------------------------------
    # Quoted in cents, agorot and fils.
    _share("XJSE:NPN", "NPN.JO", "ZAR", 100),
    _share("XTAE:TEVA", "TEVA.TA", "ILS", 100),
    _share("XKUW:NBK", "NBK.KW", "KWD", 1000),
    _share("XSAU:2222", "2222.SR", "SAR"),
    _share("DSMD:QNBK", "QNBK.QA", "QAR"),
    _share("XDFM:EMAAR", "EMAAR.AE", "AED"),
    # --- What has no exchange --------------------------------------------------------
    ProofTicker("FUND:VFIAX", "VFIAX", "fund", "USD"),
    ProofTicker("CRYPTO:BTC-USD", "BTC-USD", "crypto", "USD"),
    ProofTicker("CRYPTO:ETH-EUR", "ETH-EUR", "crypto", "EUR"),
    ProofTicker("INDEX:FTSE", "^FTSE", "index", "GBP"),
    ProofTicker("INDEX:GSPC", "^GSPC", "index", "USD"),
    ProofTicker("FX:GBPJPY", "GBPJPY=X", "fx", "JPY"),
)

# Symbols Yahoo writes with a suffix the table reads but never writes, and the identity
# each must resolve to. London's international order book, quoted in dollars.
FURTHER_SPELLINGS: tuple[tuple[str, str], ...] = (("XLON:SMSN", "SMSN.IL"),)

# Exchanges in the table for which no ticker passes the proof, and why. There are none:
# an exchange Stocker lists as supported is one that was proved on a live listing.
UNPROVEN: dict[str, str] = {}

# Exchanges taken out of the table because nothing on them could be proved, and why
# (2026-11-18). None may come back without a ticker in ``PROOF``.
REMOVED: dict[str, str] = {
    "XBER": "Yahoo lists nothing under the .BE suffix",
    "XPHS": "Yahoo lists nothing under the .PS suffix",
    "XCAI": (
        "Yahoo's symbols made of a Cairo ticker (.CA) have been frozen since 2024-07-23, "
        "and its live ones, made of an ISIN, carry no currency"
    ),
}

# Exchanges proved by a ticker here, with one thing in their entry that no ticker
# could confirm, and what it is.
PARTLY_UNPROVEN: dict[str, str] = {
    "XTSX": "the class separator: no class share was found to try it on",
    "XCNQ": "the class separator: no class share was found to try it on",
    "NEOE": "the class separator: no class share was found to try it on",
}
