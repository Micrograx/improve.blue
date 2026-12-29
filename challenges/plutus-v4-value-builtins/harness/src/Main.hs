{-# LANGUAGE BangPatterns #-}
{-# LANGUAGE LambdaCase #-}
-- A Value has to be made anew for each op in every repetition. GHC must not move
-- that out of the loop, or make one for two ops. The judge's tests look at it.
{-# OPTIONS_GHC -fno-cse -fno-full-laziness #-}

-- | Judge harness for plutus-v4-value-builtins.
-- Built identically against the pinned upstream plutus-core (.bin/reference)
-- and against candidate/ (.bin/candidate).
--
-- Subcommands, for a WORKLOAD that 'loadWorkload' reads into plain data:
--   harness digest WORKLOAD                one line per op: "ok <hex>" | "err" | "inv-fail <msg>" | "exc"
--   harness nf     WORKLOAD                one line per op: "nf <thunks> <funs>" | "nf budget" | "err" | "exc"
--   harness bench  WORKLOAD REPS [FILTER]  REPS times: make each op's Values and run it (0 = load only)
--   harness build  WORKLOAD REPS [FILTER]  the same without running the ops: what bench spends on their Values
--   harness time   WORKLOAD REPS           as bench; prints the seconds of the ops, and those of making the Values
--
-- digest and nf go through the ops twice: first with the Values that the ops take
-- made in one step, as bench makes them ('inBulk'), then by insertCoin, one entry
-- after another ('byCoins'). They look at those Values too.
module Main (main) where

import qualified Codec.Serialise as CBOR
import Control.DeepSeq (rnf)
import Control.Exception (SomeException, evaluate, try)
import Control.Monad (foldM, forM_, replicateM_)
import Data.Bits (xor)
import Data.ByteString (ByteString)
import qualified Data.ByteString as BS
import qualified Data.ByteString.Lazy as BSL
import Data.Hashable (hash)
import Data.Foldable (foldlM, toList)
import Data.List (foldl')
import Data.Map.Internal (Map (..))
import qualified Data.Map.Strict as Map
import Data.Word (Word64)
import GHC.Clock (getMonotonicTime)
import Numeric (showHex)
import System.Environment (getArgs)
import System.Exit (exitFailure)
import System.IO (hPutStrLn, stderr)
import System.Mem (performMajorGC)

import HeapWalk (unevaluated)
import qualified PlutusCore.Arrays as Arrays
import PlutusCore.Builtin (BuiltinResult (..))
import PlutusCore.Data (Data)
import qualified PlutusCore.Flat as Flat
import qualified PlutusCore.Value as Value
import Workload (Entries, Op (..), loadWorkload, opName)

-- | A Value from its entries, by PlutusCore.Value's own constructor for a map.
-- All that a candidate makes of a key, an amount or a Value is made here, so
-- it is counted, and serves the one op that the Value is made for.
inBulk :: Entries -> Value.Value
inBulk = Value.pack . outer
  where
    -- The same tree with other keys and leaves, which is the cheapest way.
    outer Tip = Tip
    outer (Bin n c ts l r) = Bin n (key c) (inner ts) (outer l) (outer r)
    inner Tip = Tip
    inner (Bin n t q l r) = Bin n (key t) (amount q) (inner l) (inner r)
    key b = case Value.k b of
      Just !name -> name
      Nothing -> error "key over 32 bytes"
    amount i = case Value.quantity i of
      Just !q -> q
      Nothing -> error "amount outside 128 bits"
{-# NOINLINE inBulk #-}

-- | The same Value by insertCoin.
byCoins :: Entries -> Value.Value
byCoins es = case foldlM insert Value.empty [(c, t, q) | (c, ts) <- Map.toAscList es, (t, q) <- Map.toAscList ts] of
  BuiltinSuccess v -> v
  BuiltinSuccessWithLogs _ v -> v
  BuiltinFailure _ _ -> error "insertCoin failed"
  where
    insert v (c, t, q) = Value.insertCoin c t q v

-- | The op with its Values made, each for itself.
withValues :: (Entries -> Value.Value) -> Op Entries -> IO (Op Value.Value)
withValues make = traverse (evaluate . make)
{-# INLINE withValues #-}

-- | Unified typed result so 'bench', 'digest', and 'nf' execute identical code paths.
data OpOut
  = OutValue !Value.Value
  | OutPolicies ![ByteString]
  | OutInteger !Integer
  | OutBool !Bool
  | OutData !Data
  | OutArray ![ByteString]
  | OutAccessors !Int !Int !Int !Int !Int

-- | Force result for `bench`: evaluate `OutValue` to WHNF and demand all 5 O(1)
-- exported accessors/caches so no deferred-cache or deferred-merge representation
-- can defer work past timed mutations, without calling candidate-owned `NFData`.
forceBenchOut :: OpOut -> ()
forceBenchOut = \case
  OutValue v ->
    Value.totalSize v
      `seq` Value.maxInnerSize v
      `seq` Value.negativeAmounts v
      `seq` Map.size (Value.negativesByPolicy v)
      `seq` Map.size (Value.unpack v)
      `seq` ()
  OutPolicies ps -> rnf ps
  OutInteger i -> rnf i
  OutBool b -> rnf b
  OutData d -> rnf d
  OutArray xs -> rnf xs
  OutAccessors a b c d e -> a `seq` b `seq` c `seq` d `seq` e `seq` ()

-- | Force result for `nf` (HeapWalk) and `digest`: evaluate `OutValue` only to
-- pure WHNF (never calling candidate `NFData` or forcing lazy fields via `unpack`)
-- so `HeapWalk.unevaluated` inspects the exact raw closures returned by the builtin.
forceNfOut :: OpOut -> ()
forceNfOut = \case
  OutValue v -> v `seq` ()
  out -> forceBenchOut out

evalOp :: Op Value.Value -> BuiltinResult OpOut
evalOp = \case
  OpInsertCoin v c t q -> OutValue <$> Value.insertCoin c t q v
  OpUnionValue a b -> OutValue <$> Value.unionValue a b
  OpUnValueData d -> OutValue <$> Value.unValueData d
  OpScaleValue s v -> OutValue <$> Value.scaleValue s v
  OpKeepPolicies ps v -> OutValue <$> Value.keepPolicies ps v
  OpDropPolicies ps v -> OutValue <$> Value.dropPolicies ps v
  OpPolicies v -> BuiltinSuccess (OutPolicies (Value.policies v))
  OpAssetCount v -> BuiltinSuccess (OutInteger (toInteger (Value.totalSize v)))
  OpLookupCoin c t v -> BuiltinSuccess (OutInteger (Value.lookupCoin c t v))
  OpValueContains a b -> OutBool <$> Value.valueContains a b
  OpValueData v -> OutData <$> Value.valueData v
  OpMultiIndexArray arr is -> OutArray <$> Arrays.multiIndexArray arr is
  OpAccessors v ->
    -- Exercises the exact accessors CEK ExMemoryUsage & downstream consumers rely on,
    -- defeating representations that omit caches and recompute them lazily on demand.
    let !ts = Value.totalSize v
        !mi = Value.maxInnerSize v
        !na = Value.negativeAmounts v
        !np = Map.size (Value.negativesByPolicy v)
        !ou = Map.size (Value.unpack v)
     in BuiltinSuccess (OutAccessors ts mi na np ou)
  OpChainNegFilter v c t q p -> do
    v1 <- Value.insertCoin c t q v
    v2 <- Value.dropPolicies [p] v1
    ok <- Value.valueContains v2 Value.empty
    pure (OutValue (if ok then v2 else Value.empty))

-- | Independently verify all 5 PlutusCore.Value invariants, codecs, and constructors.
checkValueInvariants :: Value.Value -> Maybe String
checkValueInvariants v
  | any Map.null (Map.elems outer) =
      Just "empty-inner-map"
  | any (any (== Value.zeroQuantity) . Map.elems) (Map.elems outer) =
      Just "zero-quantity"
  | Value.totalSize v /= expectedTotal =
      Just ("totalSize-mismatch:" <> show (Value.totalSize v) <> "/=" <> show expectedTotal)
  | Value.maxInnerSize v /= expectedMaxInner =
      Just ("maxInnerSize-mismatch:" <> show (Value.maxInnerSize v) <> "/=" <> show expectedMaxInner)
  | Value.negativesByPolicy v /= expectedNegs =
      Just "negativesByPolicy-mismatch"
  | Value.negativeAmounts v /= expectedNegTotal =
      Just ("negativeAmounts-mismatch:" <> show (Value.negativeAmounts v) <> "/=" <> show expectedNegTotal)
  | Value.pack outer /= v =
      Just "pack-roundtrip-mismatch"
  | CBOR.deserialiseOrFail (CBOR.serialise v) /= Right v =
      Just "cbor-roundtrip-mismatch"
  | Flat.unflat (Flat.flat v) /= Right v =
      Just "flat-roundtrip-mismatch"
  | otherwise = Nothing
  where
    outer = Value.unpack v
    innerSizes = Map.size <$> Map.elems outer
    expectedTotal = sum innerSizes
    expectedMaxInner = foldl' max 0 innerSizes
    countNeg = Map.foldl' (\ !acc q -> if q < Value.zeroQuantity then acc + 1 else acc) 0
    expectedNegs = Map.mapMaybe (\m -> let !c = countNeg m in if c == 0 then Nothing else Just c) outer
    expectedNegTotal = Map.foldl' (+) 0 expectedNegs

-- | Dual 64-bit FNV-1a digest (128 bits = 32 hex chars), pure and dependency-free.
digestBytes :: BSL.ByteString -> String
digestBytes lbs = pad16 h1 <> pad16 h2
  where
    (h1, h2) = BSL.foldlChunks step (0xcbf29ce484222325, 0x84222325cbf29ce4) lbs
    step (!a, !b) chunk = BS.foldl' stepW (a, b) chunk
    stepW (!a, !b) w =
      let !w64 = fromIntegral w :: Word64
          !a' = (a `xor` w64) * 0x100000001b3
          !b' = (b `xor` (w64 + 0x9e)) * 0x00000100000001b3
       in (a', b')
    pad16 :: Word64 -> String
    pad16 w = let s = showHex w "" in replicate (16 - length s) '0' <> s

digestOut :: OpOut -> String
digestOut = \case
  OutValue v ->
    case checkValueInvariants v of
      Just why -> "inv-fail " <> why
      Nothing ->
        let meta =
              ( Value.totalSize v
              , Value.maxInnerSize v
              , Value.negativeAmounts v
              , [(Value.unK c, n) | (c, n) <- Map.toAscList (Value.negativesByPolicy v)]
              , entries v
              , hash v
              )
            payload = CBOR.serialise meta <> CBOR.serialise v <> BSL.fromStrict (Flat.flat v)
         in "ok " <> digestBytes payload
  OutPolicies ps -> "ok " <> digestBytes (CBOR.serialise ps)
  OutInteger i -> "ok " <> digestBytes (CBOR.serialise i)
  OutBool b -> "ok " <> digestBytes (CBOR.serialise b)
  OutData d -> "ok " <> digestBytes (CBOR.serialise d)
  OutArray xs -> "ok " <> digestBytes (CBOR.serialise xs)
  OutAccessors a b c d e -> "ok " <> digestBytes (CBOR.serialise (a, b, c, d, e))

runDigest :: (Entries -> Value.Value) -> [Op Entries] -> IO ()
runDigest make ops = forM_ ops $ \op -> do
  r <- try $ do
    ready <- withValues make op
    case concat (zipWith inputFault (toList op) (toList ready)) of
      [] -> maybe "err" digestOut <$> evaluate (forceResult (evalOp ready))
      why : _ -> pure ("inv-fail input " <> why)
  putStrLn (either (\e -> const "exc" (e :: SomeException)) id r)

entries :: Value.Value -> [(ByteString, [(ByteString, Integer)])]
entries v = [(Value.unK c, [(Value.unK t, Value.unQuantity q) | (t, q) <- ts]) | (c, ts) <- Value.toList v]

-- | What is wrong with a Value that was made from these entries.
inputFault :: Entries -> Value.Value -> [String]
inputFault es v = maybe id (:) (checkValueInvariants v) ["other-entries" | Map.toAscList (Map.toAscList <$> es) /= entries v]

runNf :: (Entries -> Value.Value) -> [Op Entries] -> IO ()
runNf make ops = forM_ ops $ \op -> do
  r <- try $ do
    ready <- withValues make op
    -- Before the op, which may evaluate what is left in them.
    inputs <- mapM unevaluated (toList ready)
    out <- evaluate (forceResult (evalOp ready))
    mapM (fmap (: inputs) . unevaluated) out
  putStrLn $ case r of
    Left e -> const "exc" (e :: SomeException)
    Right Nothing -> "err"
    Right (Just walks) -> case sequence walks of
      Nothing -> "nf budget"
      Just counts -> "nf " <> show (sum (map fst counts)) <> " " <> show (sum (map snd counts))

forceResult :: BuiltinResult OpOut -> Maybe OpOut
forceResult = \case
  BuiltinFailure _ _ -> Nothing
  BuiltinSuccess out -> forceNfOut out `seq` Just out
  BuiltinSuccessWithLogs _ out -> forceNfOut out `seq` Just out

-- | Runs the op, whose Values are made, and evaluates its answer.
runOp :: Op Value.Value -> IO ()
runOp op = case evalOp op of
  BuiltinFailure _ _ -> pure ()
  BuiltinSuccess out -> evaluate (forceBenchOut out)
  BuiltinSuccessWithLogs _ out -> evaluate (forceBenchOut out)
{-# NOINLINE runOp #-}

runBench :: (Op Value.Value -> IO ()) -> [Op Entries] -> Int -> IO ()
runBench run ops reps = do
  _ <- evaluate (length ops)
  performMajorGC
  replicateM_ reps $ forM_ ops $ \op -> withValues inBulk op >>= run

-- | Seconds of the ops, and of making their Values.
data Seconds = Seconds !Double !Double

runTime :: [Op Entries] -> Int -> IO ()
runTime ops reps = do
  _ <- evaluate (length ops)
  performMajorGC
  Seconds run make <- foldM (\acc _ -> foldM once acc ops) (Seconds 0 0) [1 .. reps]
  putStrLn (show run <> " " <> show make)
  where
    once (Seconds run make) op = do
      t0 <- getMonotonicTime
      ready <- withValues inBulk op
      t1 <- getMonotonicTime
      runOp ready
      t2 <- getMonotonicTime
      pure (Seconds (run + (t2 - t1)) (make + (t1 - t0)))

main :: IO ()
main = do
  args <- getArgs
  case args of
    ["digest", path] -> loadWorkload path >>= \ops -> mapM_ (`runDigest` ops) ways
    ["nf", path] -> loadWorkload path >>= \ops -> mapM_ (`runNf` ops) ways
    ["time", path, reps] -> loadWorkload path >>= \ops -> runTime ops (read reps)
    ["bench", path, reps] -> bench runOp path reps "all"
    ["bench", path, reps, filt] -> bench runOp path reps filt
    ["build", path, reps] -> bench (const (pure ())) path reps "all"
    ["build", path, reps, filt] -> bench (const (pure ())) path reps filt
    _ -> do
      hPutStrLn stderr "usage: plutus-v4-value-harness (digest | nf | time | bench | build) FILE [REPS [BUILTIN]]"
      exitFailure
  where
    ways = [inBulk, byCoins]
    bench run path reps filt = do
      ops <- loadWorkload path
      runBench run (if filt == "all" then ops else filter ((== filt) . opName) ops) (read reps)
