from fastapi import APIRouter, HTTPException, Request, Response, status, BackgroundTasks
from pydantic import BaseModel, EmailStr
import psycopg
import logging
import uuid
import secrets
from datetime import datetime, timedelta
from ..settings import settings
from ..auth import sign_jwt, check_password, hash_password, verify_jwt
import hashlib
from ..services.email import (
    send_password_reset_email,
    VERIFY_LINK_TTL,
    RESET_LINK_TTL,
    send_verification_email,
    send_affiliate_welcome_email,
    send_sponsored_agent_welcome_email,
    send_regular_agent_welcome_email,
    send_company_admin_welcome_email,
    send_rep_welcome_email,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/v1")

class LoginIn(BaseModel):
    email: EmailStr
    password: str

class LoginOut(BaseModel):
    access_token: str
    token_type: str = "bearer"

class RegisterIn(BaseModel):
    name: str
    email: EmailStr
    password: str

@router.post("/auth/login")
def login(body: LoginIn, response: Response):
    email = body.email.strip().lower()
    
    with psycopg.connect(settings.DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            # Check for too many failed login attempts (brute-force protection)
            cur.execute("""
                SELECT COUNT(*) FROM login_attempts 
                WHERE email = %s 
                AND attempted_at > NOW() - INTERVAL '15 minutes'
                AND success = FALSE
            """, (email,))
            failed_attempts = cur.fetchone()[0]
            
            if failed_attempts >= 5:
                logger.warning(f"Login blocked for {email}: too many failed attempts")
                raise HTTPException(
                    status_code=429, 
                    detail="Too many failed login attempts. Please try again in 15 minutes."
                )
            
            cur.execute("""
              SELECT id::text, account_id::text, password_hash FROM users WHERE email=%s AND is_active=TRUE
            """, (email,))
            row = cur.fetchone()
            
            # Log failed attempt if user not found
            if not row:
                cur.execute("""
                    INSERT INTO login_attempts (email, success, ip_address)
                    VALUES (%s, FALSE, NULL)
                """, (email,))
                raise HTTPException(status_code=401, detail="Invalid credentials")
            
            user_id, default_account_id, pw_hash = row
            
            if not pw_hash or not check_password(body.password, pw_hash):
                # Log failed attempt
                cur.execute("""
                    INSERT INTO login_attempts (email, success, ip_address)
                    VALUES (%s, FALSE, NULL)
                """, (email,))
                raise HTTPException(status_code=401, detail="Invalid credentials")
            
            # Log successful login
            cur.execute("""
                INSERT INTO login_attempts (email, success, ip_address)
                VALUES (%s, TRUE, NULL)
            """, (email,))
            
            cur.execute("""
                SELECT a.id::text, a.account_type,
                       a.sponsor_account_id IS NOT NULL AS is_sponsored,
                       a.parent_account_id::text
                FROM account_users au
                JOIN accounts a ON a.id = au.account_id
                WHERE au.user_id = %s::uuid
                ORDER BY 
                    CASE 
                        WHEN a.account_type = 'INDUSTRY_AFFILIATE' THEN 1
                        WHEN a.account_type = 'TITLE_COMPANY' THEN 2
                        WHEN a.id = %s::uuid THEN 3
                        ELSE 4
                    END
                LIMIT 1
            """, (user_id, default_account_id))
            account_row = cur.fetchone()
            account_id = account_row[0] if account_row else default_account_id
            account_type = account_row[1] if account_row else "REGULAR"
            is_sponsored = bool(account_row[2]) if account_row else False
            parent_account_id = account_row[3] if account_row else None
            
            cur.execute("""
                SELECT role, is_platform_admin FROM users WHERE id = %s::uuid
            """, (user_id,))
            role_row = cur.fetchone()
            user_role = (role_row[0] or "USER").upper() if role_row else "USER"
            is_platform_admin = bool(role_row[1]) if role_row else False

    token = sign_jwt({
        "sub": user_id,
        "user_id": user_id,
        "account_id": account_id,
        "role": user_role,
        "account_type": account_type,
        "is_platform_admin": is_platform_admin,
        "is_company_admin": account_type == "TITLE_COMPANY",
        "is_affiliate": account_type == "INDUSTRY_AFFILIATE",
        "is_sponsored": is_sponsored,
        "parent_account_id": parent_account_id,
        "scopes": ["reports:read", "reports:write"]
    }, settings.JWT_SECRET, ttl_seconds=3600, password_hash=pw_hash)
    
    # Set HTTP-only cookie
    response.set_cookie(
        key="mr_token",
        value=token,
        httponly=True,
        secure=True,
        samesite="lax",
        max_age=3600
    )
    
    return {"access_token": token}


@router.post("/auth/logout")
def logout(request: Request, response: Response):
    """
    Logout user by:
    1. Blacklisting the current JWT token
    2. Clearing the cookie
    """
    # Get token from cookie or Authorization header
    token = request.cookies.get("mr_token")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
    
    if token:
        # Verify and decode the token to get expiry
        claims = verify_jwt(token, settings.JWT_SECRET)
        if claims:
            # Hash the token for storage
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            exp_timestamp = claims.get("exp", 0)
            expires_at = datetime.fromtimestamp(exp_timestamp) if exp_timestamp else datetime.utcnow() + timedelta(hours=1)
            user_id = claims.get("user_id")
            
            try:
                with psycopg.connect(settings.DATABASE_URL, autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute("""
                            INSERT INTO jwt_blacklist (token_hash, user_id, expires_at)
                            VALUES (%s, %s::uuid, %s)
                            ON CONFLICT (token_hash) DO NOTHING
                        """, (token_hash, user_id, expires_at))
                logger.info(f"Token blacklisted for user {user_id}")
            except Exception as e:
                logger.error(f"Failed to blacklist token: {e}")
    
    # Clear the cookie
    response.delete_cookie(
        key="mr_token",
        path="/",
        secure=True,
        httponly=True,
        samesite="lax"
    )
    
    return {"ok": True, "message": "Logged out successfully"}


# Optional seed endpoint for dev (remove/guard in prod)
class SeedIn(BaseModel):
    account_id: str
    email: EmailStr
    password: str
    name: str = "Demo User"

SEED_DEV_ENVIRONMENTS = ("development", "test")


@router.post("/auth/seed-dev", status_code=status.HTTP_201_CREATED)
def seed_dev(body: SeedIn):
    # S2 — Hidden unless ENVIRONMENT is explicitly a local one. An allowlist
    # (LR-026): e2e, staging and any misspelling stay closed. Returning 404
    # (rather than 403) so probes can't even confirm the route exists.
    if settings.ENVIRONMENT not in SEED_DEV_ENVIRONMENTS:
        raise HTTPException(status_code=404, detail="Not Found")
    with psycopg.connect(settings.DATABASE_URL, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO users (account_id, email, password_hash, role) VALUES (%s,%s,%s,'owner') ON CONFLICT (email) DO NOTHING",
                        (body.account_id, body.email, hash_password(body.password)))
    return {"ok": True}


# Phase 29C: Accept Invite endpoint

class AcceptInviteRequest(BaseModel):
    token: str
    password: str


class AcceptInviteResponse(BaseModel):
    ok: bool
    access_token: str
    token_type: str = "bearer"
    user: dict


@router.post("/auth/register")
def register(body: RegisterIn, response: Response, background_tasks: BackgroundTasks):
    """
    Register a new user with a free account.

    Creates:
    - A new user with hashed password
    - A new REGULAR account on the free plan
    - Links user as OWNER of the account
    - Sends welcome email
    - Returns auth session (JWT + cookie)
    """
    name = body.name.strip()
    email = body.email.strip().lower()
    password = body.password
    
    # Basic validation
    if not name or not email or not password:
        raise HTTPException(
            status_code=400,
            detail="Name, email, and password are required"
        )
    
    if len(password) < 8:
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters"
        )
    
    with psycopg.connect(settings.DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # 1. Check if email already exists
            cur.execute("""
                SELECT id FROM users WHERE email = %s
            """, (email,))
            
            if cur.fetchone():
                raise HTTPException(
                    status_code=400,
                    detail="Email is already registered."
                )
            
            # 2. Create account on free plan
            # Generate a URL-safe slug from the user's name + short unique suffix
            base_slug = name.lower().replace(' ', '-').replace('.', '').replace(',', '').replace("'", '')[:40]
            unique_suffix = uuid.uuid4().hex[:8]
            account_slug = f"{base_slug}-{unique_suffix}"
            
            cur.execute("""
                INSERT INTO accounts (name, slug, account_type, plan_slug)
                VALUES (%s, %s, 'REGULAR', 'free')
                RETURNING id::text
            """, (f"{name}'s Account", account_slug))
            
            account_id = cur.fetchone()[0]
            
            # 3. Create user (email_verified=FALSE until they verify)
            password_hash = hash_password(password)
            
            cur.execute("""
                INSERT INTO users (account_id, email, password_hash, is_active, email_verified)
                VALUES (%s::uuid, %s, %s, TRUE, FALSE)
                RETURNING id::text
            """, (account_id, email, password_hash))
            
            user_id = cur.fetchone()[0]
            
            # Generate email verification token
            verification_token = secrets.token_urlsafe(32)
            verification_expires = datetime.utcnow() + VERIFY_LINK_TTL
            
            cur.execute("""
                INSERT INTO email_verification_tokens (user_id, email, token, expires_at)
                VALUES (%s::uuid, %s, %s, %s)
            """, (user_id, email, verification_token, verification_expires))
            
            # 4. Link user to account as OWNER
            cur.execute("""
                INSERT INTO account_users (account_id, user_id, role)
                VALUES (%s::uuid, %s::uuid, 'OWNER')
            """, (account_id, user_id))

            # 4b. Seed an empty default "My Sphere" contact group so the schedule
            # recipients UI shows the Groups selector from the first session.
            # Idempotent (won't duplicate) and non-fatal: a seed failure is rolled
            # back to a savepoint and logged, but must never block registration.
            try:
                with conn.transaction():
                    cur.execute("""
                        INSERT INTO contact_groups (account_id, name)
                        SELECT %s::uuid, 'My Sphere'
                        WHERE NOT EXISTS (
                            SELECT 1 FROM contact_groups
                            WHERE account_id = %s::uuid AND name = 'My Sphere'
                        )
                    """, (account_id, account_id))
            except Exception as e:
                logger.error(f"Failed to seed default 'My Sphere' group for account {account_id}: {e}")

            conn.commit()
            
            # 5. Generate JWT and set cookie
            token = sign_jwt(
                {
                    "sub": user_id,
                    "user_id": user_id,
                    "account_id": account_id,
                    "role": "USER",
                    "account_type": "REGULAR",
                    "is_platform_admin": False,
                    "is_company_admin": False,
                    "is_affiliate": False,
                    "is_sponsored": False,
                    "parent_account_id": None,
                    "scopes": ["reports:read", "reports:write"]
                },
                settings.JWT_SECRET,
                password_hash=password_hash,
                ttl_seconds=7 * 24 * 3600  # 7 days for new users
            )
            
            response.set_cookie(
                key="mr_token",
                value=token,
                httponly=True,
                secure=True,
                samesite="lax",
                max_age=7 * 24 * 60 * 60  # 7 days
            )

            # 6. Send verification email (combines welcome + verify link)
            try:
                background_tasks.add_task(send_verification_email, email, name, verification_token)
                logger.info(f"Verification email queued for {email}")
            except Exception as e:
                # Don't fail registration if email fails
                logger.error(f"Failed to queue verification email for {email}: {e}")

            # The token goes in the body as well as the cookie. The web app
            # calls this through a Next proxy, and a server-side fetch does
            # not hand the API's Set-Cookie on — the proxy writes `mr_token`
            # from `access_token`, exactly as it does for login. Without it a
            # new account was bounced from /app to /login (D-241).
            return {"ok": True, "email_verified": False, "access_token": token}


@router.post("/auth/accept-invite", response_model=AcceptInviteResponse)
def accept_invite(body: AcceptInviteRequest, response: Response, background_tasks: BackgroundTasks):
    """
    Accept an invitation and activate a sponsored agent account.
    
    Phase 29C: Completes the invite flow by:
    - Validating the invite token
    - Setting the user's password
    - Marking the token as used
    - Returning auth session
    """
    token = body.token.strip()
    password = body.password
    
    # Validate password requirements
    if len(password) < 8:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_password",
                "message": "Password must be at least 8 characters long"
            }
        )
    
    invalid_token = HTTPException(
        status_code=400,
        detail={"error": "invalid_token", "message": "Invite link is invalid or expired."},
    )

    with psycopg.connect(settings.DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # LR-017 (D-376): validating, consuming the token and setting the
            # password are one atomic operation. Before, the token was read
            # without a lock and both writes were unconditional, so two
            # concurrent accepts both succeeded and the last password won (4 of
            # 4 review runs), and a seat cancelled mid-acceptance was accepted.
            #
            # Lock order matters. Seat cancellation (services/seats.py
            # `_switch_off`) writes users, then signup_tokens, then accounts;
            # the affiliate deactivation writes accounts, users, signup_tokens.
            # So this takes the USER row first, then claims the token, and only
            # reads the account. Any other order can deadlock against a
            # concurrent cancellation.

            # 1. Whose invitation is this? A plain read, only to know which
            #    user row to lock.
            cur.execute("SELECT user_id::text FROM signup_tokens WHERE token = %s", (token,))
            named = cur.fetchone()
            if not named:
                raise invalid_token

            # 2. Lock the user. A concurrent acceptance or cancellation of the
            #    same seat waits here until the other commits.
            cur.execute("""
                SELECT id::text, email, is_active, account_id::text
                FROM users
                WHERE id = %s::uuid
                FOR UPDATE
            """, (named[0],))
            user_row = cur.fetchone()

            # 3. Claim the token: one conditional UPDATE under the user lock.
            #    A used, expired or cancelled token, or the loser of a race,
            #    matches nothing, so it can never reach the password write.
            cur.execute("""
                UPDATE signup_tokens
                SET used = TRUE
                WHERE token = %s
                  AND user_id = %s::uuid
                  AND used = FALSE
                  AND (expires_at IS NULL OR expires_at > now()::timestamp)
                RETURNING user_id::text, account_id::text
            """, (token, named[0]))
            claimed = cur.fetchone()
            if not claimed:
                conn.rollback()
                raise invalid_token
            user_id, account_id = claimed

            if not user_row:
                conn.rollback()
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "user_not_found",
                        "message": "Associated user account not found."
                    }
                )

            user_id_confirmed, email, is_active, user_account_id = user_row

            # The session is minted for the token's account; it must be the
            # user's own, or a mismatched row would sign someone into another
            # account.
            if user_account_id != account_id:
                conn.rollback()
                raise invalid_token

            if not is_active:
                # Rolled back: the token stays unused for an account that is
                # switched off, exactly as before.
                conn.rollback()
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "account_inactive",
                        "message": "This account has been deactivated."
                    }
                )

            # 4. The password, in the same transaction as the claim.
            password_hash = hash_password(password)

            cur.execute("""
                UPDATE users
                SET password_hash = %s, email_verified = TRUE, password_changed_at = NOW() AT TIME ZONE 'UTC'
                WHERE id = %s::uuid
            """, (password_hash, user_id))

            cur.execute("""
                SELECT u.role, a.account_type, u.is_platform_admin,
                       a.sponsor_account_id IS NOT NULL AS is_sponsored,
                       a.parent_account_id::text
                FROM users u
                JOIN accounts a ON u.account_id = a.id
                WHERE u.id = %s::uuid
            """, (user_id,))
            extra_row = cur.fetchone()
            user_role = (extra_row[0] or "USER").upper() if extra_row else "USER"
            account_type = extra_row[1] if extra_row else "REGULAR"
            is_platform_admin = bool(extra_row[2]) if extra_row else False
            is_sponsored = bool(extra_row[3]) if extra_row else False
            parent_account_id = extra_row[4] if extra_row else None

            # Seed an empty default "My Sphere" contact group for the activated
            # account so the schedule recipients UI shows the Groups selector from
            # the first session. accept_invite() activates a pre-existing account
            # (created at invite time), so this is guarded by NOT EXISTS to avoid a
            # duplicate if the account already has one. Non-fatal: a seed failure is
            # rolled back to a savepoint and logged, never blocking invite acceptance.
            try:
                with conn.transaction():
                    cur.execute("""
                        INSERT INTO contact_groups (account_id, name)
                        SELECT %s::uuid, 'My Sphere'
                        WHERE NOT EXISTS (
                            SELECT 1 FROM contact_groups
                            WHERE account_id = %s::uuid AND name = 'My Sphere'
                        )
                    """, (account_id, account_id))
            except Exception as e:
                logger.error(f"Failed to seed default 'My Sphere' group for account {account_id}: {e}")

            conn.commit()
            
            # 5. Generate auth session (JWT)
            access_token = sign_jwt(
                {
                    "sub": user_id,
                    "user_id": user_id,
                    "account_id": account_id,
                    "role": user_role,
                    "account_type": account_type,
                    "is_platform_admin": is_platform_admin,
                    "is_company_admin": account_type == "TITLE_COMPANY",
                    "is_affiliate": account_type == "INDUSTRY_AFFILIATE",
                    "is_sponsored": is_sponsored,
                    "parent_account_id": parent_account_id,
                    "scopes": ["reports:read", "reports:write"]
                },
                settings.JWT_SECRET,
                password_hash=password_hash,
                ttl_seconds=7 * 24 * 3600  # 7 days for new users
            )
            
            # 6. Set HTTP-only cookie (same pattern as login)
            response.set_cookie(
                key="mr_token",
                value=access_token,
                httponly=True,
                secure=True,
                samesite="lax",
                max_age=7 * 24 * 60 * 60  # 7 days
            )
            
            # 7. Send welcome onboarding email (non-fatal)
            try:
                cur.execute("""
                    SELECT a.account_type, a.sponsor_account_id,
                           a.parent_account_id,
                           a.name AS own_account_name,
                           COALESCE(ab.brand_display_name, sa.name) AS sponsor_name,
                           COALESCE(pab.brand_display_name, pa.name) AS parent_name,
                           u.first_name,
                           a.plan_slug,
                           (SELECT NULLIF(TRIM(COALESCE(su.first_name, '') || ' ' || COALESCE(su.last_name, '')), '')
                              FROM account_users sau JOIN users su ON su.id = sau.user_id
                             WHERE sau.account_id = a.sponsor_account_id AND sau.role = 'OWNER'
                             LIMIT 1) AS sponsor_owner_name
                    FROM accounts a
                    JOIN account_users au ON au.account_id = a.id
                    LEFT JOIN accounts sa ON sa.id = a.sponsor_account_id
                    LEFT JOIN affiliate_branding ab ON ab.account_id = a.sponsor_account_id
                    LEFT JOIN accounts pa ON pa.id = a.parent_account_id
                    LEFT JOIN affiliate_branding pab ON pab.account_id = a.parent_account_id
                    LEFT JOIN users u ON u.id = au.user_id
                    WHERE au.user_id = %s::uuid
                    LIMIT 1
                """, (user_id,))
                acct_row = cur.fetchone()
                if acct_row:
                    (acct_type, sponsor_id, parent_id, own_name, sponsor_name, parent_name,
                     first_name, plan_slug, sponsor_owner_name) = acct_row
                    if acct_type == "TITLE_COMPANY":
                        background_tasks.add_task(
                            send_company_admin_welcome_email,
                            email, first_name, own_name or "your company",
                        )
                    elif acct_type == "INDUSTRY_AFFILIATE" and parent_id:
                        background_tasks.add_task(
                            send_rep_welcome_email,
                            email, first_name, parent_name or "your company",
                        )
                    elif acct_type == "INDUSTRY_AFFILIATE":
                        background_tasks.add_task(
                            send_affiliate_welcome_email, email, first_name
                        )
                    elif sponsor_id:
                        background_tasks.add_task(
                            send_sponsored_agent_welcome_email,
                            email, first_name, sponsor_name or "your title company",
                            rep_name=sponsor_owner_name or "",
                            plan_slug=plan_slug or "sponsored_free",
                        )
                    else:
                        background_tasks.add_task(
                            send_regular_agent_welcome_email, email, first_name
                        )
            except Exception as e:
                logger.error(f"Failed to queue welcome email for {email}: {e}")

            # 8. Return response
            return {
                "ok": True,
                "access_token": access_token,
                "token_type": "bearer",
                "account_type": account_type,
                "user": {
                    "id": user_id,
                    "email": email,
                    "primary_account_id": account_id
                }
            }


# ============ Password Reset ============

class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


@router.post("/auth/forgot-password")
def forgot_password(body: ForgotPasswordRequest, background_tasks: BackgroundTasks):
    """
    Request a password reset email.
    
    Always returns success to prevent email enumeration attacks.
    If the email exists, sends a reset link valid for 1 hour.
    """
    email = body.email.strip().lower()
    
    with psycopg.connect(settings.DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Check if user exists
            cur.execute("""
                SELECT id::text, first_name, email
                FROM users 
                WHERE email = %s AND is_active = TRUE
            """, (email,))
            
            user_row = cur.fetchone()
            
            if user_row:
                user_id, first_name, user_email = user_row
                
                # Invalidate any existing reset tokens for this user
                cur.execute("""
                    UPDATE password_reset_tokens
                    SET used_at = NOW()
                    WHERE user_id = %s::uuid AND used_at IS NULL
                """, (user_id,))
                
                # Generate secure token
                reset_token = secrets.token_urlsafe(32)
                expires_at = datetime.utcnow() + RESET_LINK_TTL
                
                # Store token
                cur.execute("""
                    INSERT INTO password_reset_tokens (user_id, token, expires_at)
                    VALUES (%s::uuid, %s, %s)
                """, (user_id, reset_token, expires_at))
                
                conn.commit()
                
                # Send email in background
                user_name = first_name or user_email.split('@')[0]
                try:
                    background_tasks.add_task(
                        send_password_reset_email,
                        user_email,
                        user_name,
                        reset_token
                    )
                    logger.info(f"Password reset email queued for {email}")
                except Exception as e:
                    logger.error(f"Failed to queue password reset email: {e}")
            else:
                # User not found - still commit to avoid timing attacks
                conn.commit()
                logger.info(f"Password reset requested for non-existent email: {email}")
    
    # Always return success to prevent email enumeration
    return {
        "ok": True,
        "message": "If an account exists with this email, you will receive a password reset link."
    }


@router.post("/auth/reset-password")
def reset_password(body: ResetPasswordRequest, response: Response):
    """
    Reset password using a valid reset token.
    
    Token is single-use and expires after 1 hour.
    Returns new auth session on success.
    """
    token = body.token.strip()
    new_password = body.new_password
    
    # Validate password
    if len(new_password) < 8:
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 8 characters long"
        )
    
    with psycopg.connect(settings.DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Find valid token
            cur.execute("""
                SELECT 
                    prt.id::text,
                    prt.user_id::text,
                    prt.expires_at <= NOW() AS expired,
                    prt.used_at,
                    u.email,
                    u.account_id::text,
                    u.is_active
                FROM password_reset_tokens prt
                JOIN users u ON u.id = prt.user_id
                WHERE prt.token = %s FOR UPDATE OF prt, u
            """, (token,))
            
            row = cur.fetchone()
            
            if not row:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or expired reset link. Please request a new one."
                )
            
            token_id, user_id, expired, used_at, email, account_id, is_active = row
            
            # Check if already used
            if used_at is not None:
                raise HTTPException(
                    status_code=400,
                    detail="This reset link has already been used. Please request a new one."
                )
            
            # Check if expired
            if expired:
                raise HTTPException(
                    status_code=400,
                    detail="This reset link has expired. Please request a new one."
                )
            
            # Check if user is still active
            if not is_active:
                raise HTTPException(
                    status_code=400,
                    detail="This account has been deactivated."
                )
            
            # Hash new password
            password_hash = hash_password(new_password)
            
            # Update user's password
            cur.execute("""
                UPDATE users
                SET password_hash = %s, password_changed_at = NOW() AT TIME ZONE 'UTC', updated_at = NOW()
                WHERE id = %s::uuid
            """, (password_hash, user_id))
            
            # Mark token as used
            cur.execute("""
                UPDATE password_reset_tokens
                SET used_at = NOW()
                WHERE id = %s::uuid
            """, (token_id,))
            
            cur.execute("""
                SELECT u.role, a.account_type, u.is_platform_admin,
                       a.sponsor_account_id IS NOT NULL AS is_sponsored,
                       a.parent_account_id::text
                FROM users u
                JOIN accounts a ON u.account_id = a.id
                WHERE u.id = %s::uuid
            """, (user_id,))
            extra_row = cur.fetchone()
            user_role = (extra_row[0] or "USER").upper() if extra_row else "USER"
            account_type = extra_row[1] if extra_row else "REGULAR"
            is_platform_admin = bool(extra_row[2]) if extra_row else False
            is_sponsored = bool(extra_row[3]) if extra_row else False
            parent_account_id = extra_row[4] if extra_row else None
            
            conn.commit()
            
            # Generate new auth session
            access_token = sign_jwt(
                {
                    "sub": user_id,
                    "user_id": user_id,
                    "account_id": account_id,
                    "role": user_role,
                    "account_type": account_type,
                    "is_platform_admin": is_platform_admin,
                    "is_company_admin": account_type == "TITLE_COMPANY",
                    "is_affiliate": account_type == "INDUSTRY_AFFILIATE",
                    "is_sponsored": is_sponsored,
                    "parent_account_id": parent_account_id,
                    "scopes": ["reports:read", "reports:write"]
                },
                settings.JWT_SECRET,
                password_hash=password_hash,
                ttl_seconds=3600
            )
            
            # Set cookie
            response.set_cookie(
                key="mr_token",
                value=access_token,
                httponly=True,
                secure=True,
                samesite="lax",
                max_age=3600
            )
            
            logger.info(f"Password reset successful for user {user_id}")
            
            return {
                "ok": True,
                "message": "Password reset successful. You are now logged in.",
                "access_token": access_token
            }


# ============ Email Verification ============

class VerifyEmailRequest(BaseModel):
    token: str


class ResendVerificationRequest(BaseModel):
    email: EmailStr


@router.post("/auth/verify-email")
def verify_email(body: VerifyEmailRequest, background_tasks: BackgroundTasks):
    """
    Verify user's email address using the token from the verification email.
    """
    token = body.token.strip()
    
    with psycopg.connect(settings.DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Find valid token
            # Expiry is decided by the database. `expires_at` is TIMESTAMPTZ, so
            # psycopg returns an aware datetime, and comparing it with the naive
            # `datetime.utcnow()` raised TypeError: every verification was a 500.
            # Same fix as reset_password (#308). FOR UPDATE: two clicks on one
            # link cannot both pass the "not yet verified" check.
            cur.execute("""
                SELECT 
                    evt.id::text,
                    evt.user_id::text,
                    evt.email,
                    evt.expires_at <= NOW() AS expired,
                    evt.verified_at
                FROM email_verification_tokens evt
                WHERE evt.token = %s
                FOR UPDATE OF evt
            """, (token,))
            
            row = cur.fetchone()
            
            if not row:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid verification link."
                )
            
            token_id, user_id, email, expired, verified_at = row
            
            # Check if already verified
            if verified_at is not None:
                return {"ok": True, "message": "Email already verified."}
            
            # Check if expired
            if expired:
                raise HTTPException(
                    status_code=400,
                    detail="Verification link has expired. Please request a new one."
                )
            
            # Mark token as verified
            cur.execute("""
                UPDATE email_verification_tokens
                SET verified_at = NOW()
                WHERE id = %s::uuid
            """, (token_id,))
            
            # Update user's email_verified status
            cur.execute("""
                UPDATE users
                SET email_verified = TRUE, updated_at = NOW()
                WHERE id = %s::uuid
            """, (user_id,))
            
            conn.commit()
            
            logger.info(f"Email verified for user {user_id}")

            # Send welcome onboarding email for self-registered users (non-fatal)
            try:
                cur.execute("""
                    SELECT u.first_name, a.sponsor_account_id
                    FROM users u
                    JOIN account_users au ON au.user_id = u.id
                    JOIN accounts a ON a.id = au.account_id
                    WHERE u.id = %s::uuid
                    LIMIT 1
                """, (user_id,))
                vrow = cur.fetchone()
                if vrow and not vrow[1]:
                    background_tasks.add_task(
                        send_regular_agent_welcome_email, email, vrow[0]
                    )
            except Exception as e:
                logger.error(f"Failed to queue welcome email after verification for {user_id}: {e}")

            return {
                "ok": True,
                "message": "Email verified successfully!"
            }


@router.post("/auth/resend-verification")
def resend_verification(body: ResendVerificationRequest, background_tasks: BackgroundTasks):
    """
    Resend email verification link.
    """
    email = body.email.strip().lower()
    
    with psycopg.connect(settings.DATABASE_URL, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Check if user exists and is not verified
            cur.execute("""
                SELECT id::text, first_name, email_verified
                FROM users
                WHERE email = %s AND is_active = TRUE
            """, (email,))
            
            row = cur.fetchone()
            
            if not row:
                # Don't reveal if user exists
                return {"ok": True, "message": "If your email is registered, you'll receive a verification link."}
            
            user_id, first_name, email_verified = row
            
            if email_verified:
                return {"ok": True, "message": "Email is already verified."}
            
            # Invalidate existing tokens
            cur.execute("""
                UPDATE email_verification_tokens
                SET verified_at = NOW()
                WHERE user_id = %s::uuid AND verified_at IS NULL
            """, (user_id,))
            
            # Generate new token
            verification_token = secrets.token_urlsafe(32)
            verification_expires = datetime.utcnow() + VERIFY_LINK_TTL
            
            cur.execute("""
                INSERT INTO email_verification_tokens (user_id, email, token, expires_at)
                VALUES (%s::uuid, %s, %s, %s)
            """, (user_id, email, verification_token, verification_expires))
            
            conn.commit()
            
            # Send verification email
            user_name = first_name or email.split('@')[0]
            try:
                background_tasks.add_task(send_verification_email, email, user_name, verification_token)
                logger.info(f"Verification email re-sent to {email}")
            except Exception as e:
                logger.error(f"Failed to send verification email: {e}")
            
            return {"ok": True, "message": "If your email is registered, you'll receive a verification link."}



