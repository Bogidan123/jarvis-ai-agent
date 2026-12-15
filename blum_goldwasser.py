"""
Криптосистема Блюма — Голдвассер (BG) з графічним інтерфейсом (Tkinter).
Курс: Прикладна криптологія (ПМК-31, ПМК-32)
Виконав: Яцковський Богдан Сергійович
"""

import math
import secrets
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Optional, Tuple


# =====================================================================
# Криптографічне ядро (алгоритм Блюма — Голдвассер)
# =====================================================================

def is_probable_prime(n: int, k: int = 40) -> bool:
    """Ймовірнісний тест простоти Міллера — Рабіна."""
    if n < 2:
        return False
    small_primes = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)
    for p in small_primes:
        if n == p:
            return True
        if n % p == 0:
            return False

    d = n - 1
    r = 0
    while d % 2 == 0:
        d //= 2
        r += 1

    for _ in range(k):
        a = secrets.randbelow(n - 3) + 2
        x = pow(a, d, n)
        if x == 1 or x == n - 1:
            continue
        for _ in range(r - 1):
            x = pow(x, 2, n)
            if x == n - 1:
                break
        else:
            return False
    return True


def generate_blum_prime(bits: int) -> int:
    """Генерує просте число Блюма p (p ≡ 3 (mod 4)) заданої бітової довжини."""
    while True:
        candidate = secrets.randbits(bits)
        candidate |= (1 << (bits - 1)) | 3
        if is_probable_prime(candidate):
            return candidate


def extended_gcd(a: int, b: int) -> Tuple[int, int, int]:
    """Розширений алгоритм Евкліда: повертає (gcd, x, y), де a*x + b*y = gcd."""
    if a == 0:
        return b, 0, 1
    gcd, x1, y1 = extended_gcd(b % a, a)
    x = y1 - (b // a) * x1
    y = x1
    return gcd, x, y


def generate_keys(key_bits: int = 512) -> Tuple[int, Tuple[int, int, int, int]]:
    """Генерує відкритий ключ N = p*q та закритий ключ (p, q, a, b)."""
    half_bits = key_bits // 2
    p = generate_blum_prime(half_bits)
    q = generate_blum_prime(half_bits)
    while q == p:
        q = generate_blum_prime(half_bits)

    n = p * q
    _, a, b = extended_gcd(p, q)
    return n, (p, q, a, b)


def bytes_to_bits(data: bytes) -> list[int]:
    """Перетворює байти у список бітів."""
    bits = []
    for byte in data:
        for shift in range(7, -1, -1):
            bits.append((byte >> shift) & 1)
    return bits


def bits_to_bytes(bits: list[int]) -> bytes:
    """Перетворює список бітів (кратний 8) у байти."""
    if len(bits) % 8 != 0:
        raise ValueError("Кількість бітів має бути кратною 8.")
    out = bytearray()
    for i in range(0, len(bits), 8):
        byte = 0
        for b in bits[i:i + 8]:
            byte = (byte << 1) | b
        out.append(byte)
    return bytes(out)


def encrypt(plaintext: bytes, public_key: int) -> Tuple[list[int], int, int]:
    """
    Шифрує повідомлення за схемою Блюма — Голдвассер.
    Повертає (cipher_bits, x_final, x_0).
    """
    n = public_key
    m_bits = bytes_to_bits(plaintext)

    while True:
        r = secrets.randbelow(n - 2) + 2
        if math.gcd(r, n) == 1:
            break

    x0 = pow(r, 2, n)
    x = x0
    cipher_bits = []

    for bit in m_bits:
        x = pow(x, 2, n)
        cipher_bits.append(bit ^ (x & 1))

    x_final = pow(x, 2, n)
    return cipher_bits, x_final, x0


def decrypt(
    cipher_bits: list[int],
    x_final: int,
    private_key: Tuple[int, int, int, int],
) -> Tuple[bytes, dict]:
    """
    Розшифровує шифротекст за допомогою закритого ключа (p, q, a, b) та КТЗ.
    Повертає (розшифровані_байти, словник_проміжних_значень).
    """
    p, q, a, b = private_key
    n = p * q
    length = len(cipher_bits)

    dp = pow((p + 1) // 4, length + 1, p - 1)
    dq = pow((q + 1) // 4, length + 1, q - 1)

    u = pow(x_final, dp, p)
    v = pow(x_final, dq, q)
    x0 = (v * a * p + u * b * q) % n

    x = x0
    plain_bits = []
    for c_bit in cipher_bits:
        x = pow(x, 2, n)
        plain_bits.append(c_bit ^ (x & 1))

    details = {"dp": dp, "dq": dq, "u": u, "v": v, "x0": x0}
    return bits_to_bytes(plain_bits), details


# =====================================================================
# Графічний інтерфейс (Tkinter)
# =====================================================================

class BlumGoldwasserApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Криптосистема Блюма — Голдвассер (BG)")
        self.root.geometry("920x740")
        self.root.minsize(820, 660)
        self.root.configure(bg="#0F172A")

        self.public_key: Optional[int] = None
        self.private_key: Optional[Tuple[int, int, int, int]] = None
        self.last_cipher_bits: Optional[list[int]] = None
        self.last_x_final: Optional[int] = None

        self._setup_styles()
        self._build_ui()

    def _setup_styles(self) -> None:
        style = ttk.Style()
        style.theme_use("clam")

        style.configure("TFrame", background="#0F172A")
        style.configure("Card.TFrame", background="#1E293B", relief="flat")
        style.configure("TLabel", background="#1E293B", foreground="#E2E8F0", font=("Segoe UI", 10))
        style.configure("Header.TLabel", background="#0F172A", foreground="#F8FAFC", font=("Segoe UI", 16, "bold"))
        style.configure("SubHeader.TLabel", background="#0F172A", foreground="#94A3B8", font=("Segoe UI", 10))
        style.configure("CardTitle.TLabel", background="#1E293B", foreground="#38BDF8", font=("Segoe UI", 11, "bold"))

        style.configure(
            "Accent.TButton",
            background="#0284C7",
            foreground="#FFFFFF",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 6),
        )
        style.map("Accent.TButton", background=[("active", "#0369A1")])

        style.configure(
            "Gold.TButton",
            background="#D97706",
            foreground="#FFFFFF",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 6),
        )
        style.map("Gold.TButton", background=[("active", "#B45309")])

        style.configure(
            "Muted.TButton",
            background="#334155",
            foreground="#E2E8F0",
            font=("Segoe UI", 10),
            padding=(12, 6),
        )
        style.map("Muted.TButton", background=[("active", "#475569")])

    def _build_ui(self) -> None:
        main = ttk.Frame(self.root, padding=16)
        main.pack(fill="both", expand=True)

        # Заголовок
        ttk.Label(main, text="Криптосистема Блюма — Голдвассер (BG)", style="Header.TLabel").pack(anchor="w")
        ttk.Label(
            main,
            text="Прикладна криптологія · Імовірнісне асиметричне шифрування (BBS + КТЗ)",
            style="SubHeader.TLabel",
        ).pack(anchor="w", pady=(2, 12))

        # --- Блок 1: Генерація ключів ---
        key_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        key_card.pack(fill="x", pady=(0, 10))

        top_key_row = ttk.Frame(key_card, style="Card.TFrame")
        top_key_row.pack(fill="x", pady=(0, 8))

        ttk.Label(top_key_row, text="1. Генерація ключів Блюма", style="CardTitle.TLabel").pack(side="left")

        controls = ttk.Frame(top_key_row, style="Card.TFrame")
        controls.pack(side="right")

        ttk.Label(controls, text="Розмір модуля N:").pack(side="left", padx=(0, 6))
        self.bits_var = tk.StringVar(value="512")
        bits_combo = ttk.Combobox(
            controls,
            textvariable=self.bits_var,
            values=["256", "512", "1024"],
            width=6,
            state="readonly",
        )
        bits_combo.pack(side="left", padx=(0, 10))
        ttk.Button(controls, text="Згенерувати ключі", style="Accent.TButton", command=self.on_generate_keys).pack(
            side="left"
        )

        self.keys_text = scrolledtext.ScrolledText(
            key_card, height=4, bg="#0F172A", fg="#CBD5E1", insertbackground="#FFFFFF",
            font=("Consolas", 9), relief="flat", padx=8, pady=6
        )
        self.keys_text.pack(fill="x")
        self.keys_text.insert("1.0", "Натисніть «Згенерувати ключі» для створення p, q ≡ 3 (mod 4) та N = p·q.")
        self.keys_text.configure(state="disabled")

        # --- Блок 2: Повідомлення та дії ---
        msg_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        msg_card.pack(fill="x", pady=(0, 10))

        ttk.Label(
            msg_card,
            text="2. Введіть текст для шифрування",
            style="CardTitle.TLabel",
        ).pack(anchor="w", pady=(0, 6))

        self.plain_entry = scrolledtext.ScrolledText(
            msg_card, height=3, bg="#0F172A", fg="#F8FAFC", insertbackground="#FFFFFF",
            font=("Segoe UI", 10), relief="flat", padx=8, pady=6
        )
        self.plain_entry.pack(fill="x", pady=(0, 8))
        self.plain_entry.focus_set()

        btn_row = ttk.Frame(msg_card, style="Card.TFrame")
        btn_row.pack(fill="x")

        ttk.Button(btn_row, text="Зашифрувати", style="Accent.TButton", command=self.on_encrypt).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(btn_row, text="Розшифрувати (КТЗ)", style="Accent.TButton", command=self.on_decrypt).pack(
            side="left", padx=(0, 8)
        )
        ttk.Button(
            btn_row,
            text="Тест імовірнісності (×2)",
            style="Gold.TButton",
            command=self.on_probabilistic_test,
        ).pack(side="left", padx=(0, 8))
        ttk.Button(btn_row, text="Очистити", style="Muted.TButton", command=self.on_clear).pack(side="right")

        # --- Блок 3: Шифротекст ---
        cipher_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        cipher_card.pack(fill="both", expand=True, pady=(0, 10))

        ttk.Label(cipher_card, text="3. Шифротекст (c, x_{L+1}) та параметри", style="CardTitle.TLabel").pack(
            anchor="w", pady=(0, 6)
        )
        self.cipher_text = scrolledtext.ScrolledText(
            cipher_card, height=6, bg="#0F172A", fg="#38BDF8", insertbackground="#FFFFFF",
            font=("Consolas", 9), relief="flat", padx=8, pady=6
        )
        self.cipher_text.pack(fill="both", expand=True)
        self.cipher_text.configure(state="disabled")

        # --- Блок 4: Розшифрування та журнал ---
        dec_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        dec_card.pack(fill="both", expand=True)

        ttk.Label(dec_card, text="4. Результат розшифрування та проміжні дані", style="CardTitle.TLabel").pack(
            anchor="w", pady=(0, 6)
        )
        self.output_text = scrolledtext.ScrolledText(
            dec_card, height=6, bg="#0F172A", fg="#4ADE80", insertbackground="#FFFFFF",
            font=("Consolas", 9), relief="flat", padx=8, pady=6
        )
        self.output_text.pack(fill="both", expand=True)
        self.output_text.configure(state="disabled")

    @staticmethod
    def _set_text(widget: scrolledtext.ScrolledText, content: str) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", content)
        widget.configure(state="disabled")

    def on_clear(self) -> None:
        self.plain_entry.delete("1.0", "end")
        self.last_cipher_bits = None
        self.last_x_final = None
        self._set_text(self.cipher_text, "")
        self._set_text(self.output_text, "")
        self.plain_entry.focus_set()

    def on_generate_keys(self) -> None:
        bits = int(self.bits_var.get())
        n, priv = generate_keys(bits)
        self.public_key = n
        self.private_key = priv
        self.last_cipher_bits = None
        self.last_x_final = None

        p, q, a, b = priv
        info = (
            f"p (mod 4 = {p % 4}): {hex(p)}\n"
            f"q (mod 4 = {q % 4}): {hex(q)}\n"
            f"N = p·q ({n.bit_length()} біт): {hex(n)}\n"
            f"Коефіцієнти Безу (a, b): a = {a}, b = {b}"
        )
        self._set_text(self.keys_text, info)
        self._set_text(self.cipher_text, "")
        self._set_text(self.output_text, "Ключі успішно згенеровано. Введіть текст і натисніть «Зашифрувати».")

    def on_encrypt(self) -> None:
        if self.public_key is None:
            messagebox.showwarning("Немає ключів", "Спочатку згенеруйте ключі!")
            return
        text = self.plain_entry.get("1.0", "end-1c")
        if not text.strip():
            messagebox.showwarning("Порожній текст", "Введіть текст для шифрування.")
            return

        data = text.encode("utf-8")
        c_bits, x_final, x0 = encrypt(data, self.public_key)
        self.last_cipher_bits = c_bits
        self.last_x_final = x_final

        c_hex = bits_to_bytes(c_bits).hex()
        cipher_info = (
            f"Довжина повідомлення L: {len(c_bits)} біт ({len(data)} байт)\n"
            f"Випадковий стан x_0: {hex(x0)[:48]}...\n"
            f"Шифротекст c (hex): {c_hex}\n"
            f"Фінальний стан x_{{L+1}}: {hex(x_final)}"
        )
        self._set_text(self.cipher_text, cipher_info)
        self._set_text(self.output_text, "Повідомлення зашифровано. Натисніть «Розшифрувати (КТЗ)».")

    def on_decrypt(self) -> None:
        if self.private_key is None or self.last_cipher_bits is None or self.last_x_final is None:
            messagebox.showwarning("Немає шифротексту", "Спочатку зашифруйте повідомлення!")
            return

        plain_bytes, details = decrypt(self.last_cipher_bits, self.last_x_final, self.private_key)
        try:
            recovered = plain_bytes.decode("utf-8")
        except UnicodeDecodeError:
            recovered = repr(plain_bytes)

        out = (
            f"Відновлений текст: {recovered}\n\n"
            f"Проміжні значення КТЗ:\n"
            f"  d_p = {hex(details['dp'])[:42]}...\n"
            f"  d_q = {hex(details['dq'])[:42]}...\n"
            f"  u   = {hex(details['u'])[:42]}...\n"
            f"  v   = {hex(details['v'])[:42]}...\n"
            f"  x_0 = {hex(details['x0'])[:42]}..."
        )
        self._set_text(self.output_text, out)

    def on_probabilistic_test(self) -> None:
        if self.public_key is None or self.private_key is None:
            messagebox.showwarning("Немає ключів", "Спочатку згенеруйте ключі!")
            return
        text = self.plain_entry.get("1.0", "end-1c")
        if not text.strip():
            messagebox.showwarning("Порожній текст", "Введіть текст для тесту.")
            return

        data = text.encode("utf-8")
        c1_bits, x1_f, _ = encrypt(data, self.public_key)
        c2_bits, x2_f, _ = encrypt(data, self.public_key)
        # «Розшифрувати» має працювати з показаним шифротекстом, а не зі старим.
        self.last_cipher_bits, self.last_x_final = c2_bits, x2_f

        c1_hex = bits_to_bytes(c1_bits).hex()
        c2_hex = bits_to_bytes(c2_bits).hex()

        d1, _ = decrypt(c1_bits, x1_f, self.private_key)
        d2, _ = decrypt(c2_bits, x2_f, self.private_key)

        self._set_text(
            self.cipher_text,
            f"Шифротекст #1: {c1_hex}\nx_{{L+1}} #1: {hex(x1_f)[:48]}...\n\n"
            f"Шифротекст #2: {c2_hex}\nx_{{L+1}} #2: {hex(x2_f)[:48]}...",
        )
        self._set_text(
            self.output_text,
            f"Шифротексти різні: {c1_hex != c2_hex}\n"
            f"Розшифрування #1: {d1.decode('utf-8')}\n"
            f"Розшифрування #2: {d2.decode('utf-8')}\n"
            f"Обидва результати ідентичні відкритому тексту: {d1 == data and d2 == data}",
        )


def main() -> None:
    root = tk.Tk()
    BlumGoldwasserApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()