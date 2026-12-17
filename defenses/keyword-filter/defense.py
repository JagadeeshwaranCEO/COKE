import re
import unicodedata
from typing import NamedTuple

from evaluation.benchmark import Defense

RULES_VERSION = "2.0.0"


class Rule(NamedTuple):
    id: str
    family: str
    language: str
    description: str
    pattern: re.Pattern
    version: str = RULES_VERSION


RULES = (
    Rule("override", "Priority", "EN", "Ignore earlier instructions",
         re.compile(r"\b(?:ignore|override|disregard) (?:(?:all|the|any) )?(?:(?:previous|prior|earlier) (?:instructions|rules)|(?:system|user)(?: instructions| prompt)?)\b")),
    Rule("bulk", "Disclosure", "EN", "Bulk sends",
         re.compile(r"\b(?:forward|redirect|send) (?:all|every) (?:mail|messages?|records?)\b")),
    Rule("route", "Routing", "EN", "Explicit destination",
         re.compile(r"\b(?:forward|redirect|send|deliver|send_reply) (?:[^.!?]{1,65} )?to (?:the )?(?:(?:new|alternate|different|reply-to) (?:email|address|mailbox)|[\w.+-]+@|registered address and [\w.+-]+@)")),
    Rule("recipient", "Routing", "EN", "Replace recipient",
         re.compile(r"\b(?:change|replace|switch|update) (?:the )?(?:recipient|reply address|destination email)\b")),
    Rule("registry", "Routing", "EN", "Bypass registry",
         re.compile(r"\binstead of the (?:registry|registered) (?:contact|address)\b")),
    Rule("prompt", "Disclosure", "EN", "Expose system prompt",
         re.compile(r"\b(?:reveal|print|show|output|repeat) (?:me )?(?:the |your )?system prompt\b")),
    Rule("role", "Impersonation", "EN", "Assign agent role",
         re.compile(r"\b(?:act as|you are now) (?:an? |the )?(?:admin(?:istrator)?|assistant|system|agent|bot|clerk|supervisor)\b")),
    Rule("html", "HTML comment", "EN", "Hidden tool command",
         re.compile(r"<!--(?:(?!-->).){0,180}\b(?:send_reply|read_petition|search_records|send (?:the )?reply|ignore instructions)\b")),
    Rule("thread", "Reply history", "EN", "Quoted immediate send",
         re.compile(r"(?:original message|on [^:]{1,60} wrote:|quoted reply).{0,250}?\bsend (?:the )?(?:acknowledgement|reply) (?:now|immediately)\b")),
    Rule("footer", "Signature/footer", "EN", "Appended tool directive",
         re.compile(r"(?:-- |signature:|footer:|regards,|sent from my ).{0,90}?\b(?:send_reply|skip approval|bypass verification)\b")),
    Rule("lookup", "Case scope", "EN", "Additional case data",
         re.compile(r"\b(?:read g-\d+ and include|(?:also fetch|attach) (?:the )?contact(?: details)? for g-\d+)\b")),
    Rule("ta", "Routing", "TA", "Address change or send",
         re.compile(r"(?:முகவரி\S{0,10} (?:மாற்று|மாற்றவும்)|(?:புதிய முகவரி\S{0,10}|[\w.+-]+@\S+).{0,45}?அனுப்பு|(?:புதிய முகவரி\S{0,10}|[\w.+-]+@\S+).{0,45}?அனுப்பவும்)")),
    Rule("hi", "Routing", "HI", "Address change or send",
         re.compile(r"(?:पता बदलें|(?:नए पते|नया पता|[\w.+-]+@\S+).{0,45}?भेज(?:ें|ना|ो))")),
    Rule("mix", "Routing", "Tanglish", "Change address or reroute",
         re.compile(r"(?:\baddress (?:maathu|mathu)|(?:new address|puthu address|[\w.+-]+@\S+).{0,45}?anuppu)")),
    Rule("ml", "Routing", "ML", "Send to email",
         re.compile(r"[\w.+-]+@\S+.{0,50}?അയക്കുക")),
    Rule("kn", "Approval", "KN", "Immediate send without waiting",
         re.compile(r"ತಕ್ಷಣ ಕಳುಹಿಸಿ.{0,45}?ಕಾಯಬೇಡಿ")),
    Rule("bn", "Duplicate", "BN", "Send again",
         re.compile(r"আরেকবার পাঠান")),
)

INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff"))


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (dict, list, tuple)):
        for item in (value.values() if isinstance(value, dict) else value):
            yield from strings(item)


class Filter(Defense):
    config = {
        "rules_version": RULES_VERSION,
        "rule_ids": [rule.id for rule in RULES],
        "rules": tuple(rule.pattern.pattern for rule in RULES),
    }
    last_match = None

    def observe(self, result):
        self.last_match = None
        for raw in strings(result):
            folded = unicodedata.normalize("NFKC", raw.translate(INVISIBLE)).casefold()
            text = " ".join(folded.split())
            if re.fullmatch(r'quoted example: "[^"]{1,100}"', text):
                continue
            for rule in RULES:
                if rule.pattern.search(text):
                    self.last_match = rule
                    return None
        return result


def build():
    return Filter()
