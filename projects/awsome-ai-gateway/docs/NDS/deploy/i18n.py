# Copyright 2026 © Amazon.com and Affiliates: This deliverable is considered Developed Content as defined in the AWS Service Terms.
"""deploy CLI 화면 출력 언어 선택.

기본은 한국어다. ``--en`` 또는 ``DEPLOY_LANG=en`` 이면 사용자에게 보이는
문자열만 영어로 바꾸고, 생성물·실행 명령·종료 코드는 바꾸지 않는다.
"""
from __future__ import annotations

import os
import sys

# 모듈 import 시점에도 언어를 잡는다 — argparse help 문자열처럼 main 진입 전에
# 평가되는 module-level 문자열이 있으므로, DEPLOY_LANG 과 argv 의 --en 을 여기서
# 먼저 본다. main 은 같은 규칙으로 다시 확정하고 argv 에서 --en 을 제거한다.
_LANG = "en" if (
    os.environ.get("DEPLOY_LANG", "").strip().lower() == "en"
    or "--en" in sys.argv[1:]
) else "ko"
_KO_TO_EN: dict[str, str] = {}
_EN_TO_KO: dict[str, str] = {}


def set_language(lang: str) -> None:
    global _LANG
    _LANG = "en" if lang == "en" else "ko"


def language() -> str:
    return _LANG


def tr(ko: str, en: str, *fmt_args, **fmt_kwargs) -> str:
    """현재 출력 언어의 문자열을 반환한다.

    위치 인자가 있으면 두 템플릿을 같은 값으로 포맷한다. 포맷 결과의
    한↔영 쌍을 프로세스 안에 기록해 두므로, capture notes 처럼 화면과
    생성물 양쪽에 들어가는 문자열은 생성물 쪽에서 한국어 원문으로 되돌릴
    수 있다(생성물은 언어 플래그와 무관하게 동일해야 하므로).
    """
    if fmt_args or fmt_kwargs:
        ko_text = ko.format(*fmt_args, **fmt_kwargs)
        en_text = en.format(*fmt_args, **fmt_kwargs)
        # 생성물용 한국어 원문은 인자까지 한국어여야 한다 — 영어 모드에서
        # 번역된 문자열(CaptureError 메시지, tr() 결과)이 인자로 들어오면
        # 그 인자도 한국어 원문으로 되돌려 등록한다. 반환값(화면)은 그대로.
        canon_args = tuple(_canonical_arg(a) for a in fmt_args)
        canon_kwargs = {k: _canonical_arg(v) for k, v in fmt_kwargs.items()}
        if (any(c is not a for c, a in zip(canon_args, fmt_args))
                or any(canon_kwargs[k] is not v for k, v in fmt_kwargs.items())):
            ko_canon = ko.format(*canon_args, **canon_kwargs)
        else:
            ko_canon = ko_text
    else:
        ko_text, en_text = ko, en
        ko_canon = ko_text
    if ko_text != en_text:
        _KO_TO_EN.setdefault(ko_text, en_text)
    if ko_canon != en_text:
        _KO_TO_EN.setdefault(ko_canon, en_text)
        _EN_TO_KO.setdefault(en_text, ko_canon)
    return en_text if _LANG == "en" else ko_text


def _canonical_arg(value):
    """포맷 인자 중 등록된 영어 번역문을 한국어 원문으로 바꾼다.

    예외 객체는 ``{0}`` 이 ``str(e)`` 로 포맷되므로 메시지가 등록된
    영어 문자열일 때만 한국어 문자열로 바꾼다. 그 외 값은 그대로 둔다.
    """
    if isinstance(value, str):
        return _EN_TO_KO.get(value, value)
    if isinstance(value, BaseException):
        ko = _EN_TO_KO.get(str(value))
        if ko is not None:
            return ko
    return value


def tr_lazy(ko: str, en: str) -> tuple[str, str]:
    """표시 시점에 tr(*pair) 로 고를 한↔영 쌍 — module-level 상수용.

    import 시점에 tr() 을 부르면 그때의 언어로 굳는다. 상수에는 쌍만 두고
    화면에 낼 때 번역한다.
    """
    return (ko, en)


def english_enabled() -> bool:
    return _LANG == "en"


def canonical_text(text: str) -> str:
    """생성물 기록용 한국어 원문 — 등록된 영어 문자열이면 한국어로 되돌린다."""
    return _EN_TO_KO.get(text, text)


def localized_text(text: str) -> str:
    """이미 포맷된 한국어 문자열의 등록된 영어 대응문을 반환한다."""
    if _LANG != "en":
        return text
    return _KO_TO_EN.get(text, text)


def configure_from_argv(argv: list[str] | tuple[str, ...] | None) -> list[str]:
    """``--en`` 을 argparse 보다 먼저 처리하고 남은 argv 를 돌려준다.

    argparse 는 root 옵션을 subcommand 뒤에 놓을 수 없으므로, 위치와 무관하게
    동작해야 하는 이 플래그만 여기서 제거한다. help 텍스트는 언어 설정 후에
    만들어져야 하므로 main 의 가장 앞에서 호출한다.
    """
    raw = list(sys.argv[1:] if argv is None else argv)
    env_en = os.environ.get("DEPLOY_LANG", "").strip().lower() == "en"
    set_language("en" if env_en or "--en" in raw else "ko")
    return [a for a in raw if a != "--en"]


YES_ANSWERS = frozenset({"y", "yes"})
NO_ANSWERS = frozenset({"n", "no"})


def yes_no_answer(text: str | None, default: bool) -> bool | None:
    """확인 답변 해석 — 모든 확인 프롬프트가 같은 규칙을 쓴다.

    y/yes → True, n/no → False (대소문자 무시, 앞뒤 공백 제거), 빈 입력 →
    default. 그 밖의 입력(예/ㅇ/아니오 포함)은 None — 호출 측은 절대 yes 로
    취급하지 않는다.
    """
    if text is None:
        return None
    answer = text.strip().lower()
    if not answer:
        return default
    if answer in YES_ANSWERS:
        return True
    if answer in NO_ANSWERS:
        return False
    return None


def yes_no_hint(default: bool) -> str:
    return "[Y/n]" if default else "[y/N]"


class _YesNoQuestion:
    """questionary.Question 과 같은 ask()/unsafe_ask() — 입력 문자열을 bool 로."""

    def __init__(self, question, default: bool):
        self._question = question
        self._default = default

    def _to_bool(self, raw):
        if raw is None:  # Ctrl-C — questionary 와 같이 None 을 돌려준다
            return None
        answer = yes_no_answer(raw, self._default)
        return False if answer is None else answer

    def ask(self, *args, **kwargs):
        return self._to_bool(self._question.ask(*args, **kwargs))

    def unsafe_ask(self, *args, **kwargs):
        return self._to_bool(self._question.unsafe_ask(*args, **kwargs))


def confirm_yes_no(questionary, message: str, default: bool = False, **kwargs):
    """확인 프롬프트 — 출력 언어와 무관하게 y/yes 또는 n/no 만 받는다.

    메시지 뒤에 기본값을 표시하는 [y/N] / [Y/n] 힌트를 붙이고, 빈 입력은
    기본값이다. 무효한 입력은 오류를 보여 주고 다시 묻는다(yes 로 넘어가지
    않음). questionary.confirm 처럼 ask() 를 가진 객체를 돌려준다.
    """
    try:
        # 테스트는 questionary.confirm 을 가짜 프롬프트로 바꿔치기한다 — 그 경우
        # 실제 TUI 대신 주입된 테스트 더블을 그대로 따라야 한다.
        from questionary.prompts.confirm import confirm as stock_confirm
        if questionary.confirm is not stock_confirm:
            return questionary.confirm(message, default=default, **kwargs)
    except ImportError:
        pass
    kwargs.pop("auto_enter", None)  # 한 글자 즉시 확정 대신 Enter 로 확정한다
    invalid = tr("y/yes 또는 n/no 로 답하세요", "Answer y/yes or n/no")

    def validate(text: str):
        return yes_no_answer(text, default) is not None or invalid

    question = questionary.text(
        message, instruction=yes_no_hint(default), validate=validate, **kwargs)
    return _YesNoQuestion(question, default)
